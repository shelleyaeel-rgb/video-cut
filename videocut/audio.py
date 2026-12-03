"""Audio selection, local voice reduction, caching, and final mixing."""
from __future__ import annotations

import hashlib
import json
import math
import subprocess
import sys
import time
import wave

from .audio_model import ENGINE_VERSION, MODEL_SHA256, SAMPLE_RATE, require_model
from .media import ROOT, LoggedProcess, ffmpeg_args, run
from .paths import FROZEN

VOICE_MODES = ('keep','game_track','reduce')
MUSIC_VOICE_MODES = ('keep','instrumental')
CACHE = ROOT/'work'/'audio-cache'


def validate_modes(spec, *, has_music=True):
    voice = spec.get('voice_mode','keep')
    music = spec.get('music_voice_mode','keep') if has_music else 'keep'
    if voice not in VOICE_MODES or music not in MUSIC_VOICE_MODES:
        raise ValueError('人声处理方式无效。')
    track = None
    if voice == 'game_track':
        value = spec.get('game_audio_track')
        try:
            track = int(value)
            if isinstance(value,bool) or float(value) != track or not 0 <= track <= 63:
                raise ValueError()
        except (TypeError,ValueError,OverflowError):
            raise ValueError('请选择源文件中单独保存游戏声音的音轨。') from None
    if voice == 'reduce' or music == 'instrumental':
        require_model()
    return {'voice_mode':voice,'music_voice_mode':music,'game_audio_track':track}


def validate_tracks(cfg, meta):
    tracks = meta['audio_tracks']
    if cfg['voice_mode'] == 'game_track':
        if len(tracks)<2:
            raise ValueError('录像没有多条音轨。若唯一音轨已经是纯游戏声，请选择保留原声；否则可尝试 AI 减弱人声。')
        track = cfg['game_audio_track']
    else:
        track = cfg['audio_track']
    if tracks and not 0 <= track < len(tracks):
        raise ValueError('所选游戏音轨不存在，请重新读取录像并选择音轨。')
    return track


def pcm_segment(path, start, duration, track, ctx, *, source_duration=None, playback_rate=1.):
    count = round(duration*SAMPLE_RATE)*4
    filters = []
    if source_duration is not None:
        if not math.isfinite(playback_rate) or playback_rate <= 0 or not math.isfinite(source_duration) or source_duration <= 0:
            raise ValueError('原片时长和播放速度必须是正数。')
        filters.extend([f'atrim=duration={source_duration:.9f}', 'asetpts=PTS-STARTPTS'])
        # Slow only the gameplay track with the picture. Sample-rate conversion
        # keeps sharp impacts on their source frames; music has its own clock.
        if abs(playback_rate - 1.) > 1e-8:
            source_rate = max(1, round(SAMPLE_RATE * playback_rate))
            filters.extend([f'aresample={SAMPLE_RATE}', f'asetrate={source_rate}', f'aresample={SAMPLE_RATE}'])
    filters.extend(['apad', f'atrim=duration={duration}', 'asetpts=PTS-STARTPTS'])
    raw = run(ffmpeg_args()+['-ss',str(start),'-i',path,'-map',f'0:a:{track}','-vn','-af',','.join(filters),'-t',str(duration),'-ar',str(SAMPLE_RATE),'-ac','2','-f','s16le','-'],ctx,120)
    return raw[:count].ljust(count,b'\0')


def write_pcm(path, chunks):
    with wave.open(str(path),'wb') as dest:
        dest.setparams((2,2,SAMPLE_RATE,0,'NONE','not compressed'))
        for chunk in chunks:
            dest.writeframesraw(chunk)


def cached_audio_valid(path, expected_frames):
    try:
        with wave.open(str(path),'rb') as audio:
            if (expected_frames < 1 or audio.getnchannels() != 2 or audio.getsampwidth() != 2
                    or audio.getframerate() != SAMPLE_RATE or audio.getnframes() != expected_frames):
                return False
            audio.setpos(expected_frames - 1)
            return len(audio.readframes(1)) == 4
    # The RIFF chunk reader raises RuntimeError when a corrupt chunk length
    # seeks outside its parent (before Wave_read can report wave.Error).
    except (OSError, EOFError, wave.Error, RuntimeError):
        return False


def run_separator(source, destination, ctx, label, low, high, *, timeout=None):
    progress = destination.with_suffix('.progress.json')
    ctx.update(label,low,'CPU 正在加载人声模型，可随时取消')
    started = time.monotonic()
    worker_args = ['--separate-audio'] if FROZEN else ['-m', 'videocut.separator']
    command = [sys.executable, *worker_args, source, destination, progress]
    with LoggedProcess(command,ctx) as child:
        last = None
        while True:
            ctx.check()
            try:
                child.process.wait(timeout=.25)
                break
            except subprocess.TimeoutExpired:
                if timeout is not None and time.monotonic()-started > timeout:
                    child.outcome='timeout'
                    raise RuntimeError('AI 人声处理超过 30 分钟，请缩短成片或使用独立游戏音轨。')
                try:
                    state = json.loads(progress.read_text(encoding='utf-8'))
                    done,total=state['done'],max(1,state['total'])
                    if (done,total) != last:
                        ctx.update(label,low+(high-low)*done/total,f'CPU · {done} / {total} 段')
                        last=(done,total)
                except (OSError,ValueError,KeyError):
                    pass
        child.check_result()
    ctx.check()
    return json.loads(progress.read_text(encoding='utf-8'))


def reduce_voice(source, destination, ctx, label, low, high):
    require_model(verify=True)
    with source.open('rb') as file:
        digest = hashlib.file_digest(file,'sha256').hexdigest()
    key = hashlib.sha256(f'{digest}:{MODEL_SHA256}:{ENGINE_VERSION}'.encode()).hexdigest()
    cached = CACHE/f'{key}.wav'
    with wave.open(str(source),'rb') as audio:
        frames = audio.getnframes()
    if cached_audio_valid(cached,frames):
        ctx.update(label,high,'复用已处理的音频')
        ctx.record('audio_cache_hit',source=str(source),cache_key=key)
        return cached, {'mode':'ai','model_sha256':MODEL_SHA256,'device':'CPU','cache_hit':True}
    details = run_separator(source, destination, ctx, label, low, high, timeout=1800)
    if not cached_audio_valid(destination,frames):
        raise RuntimeError('人声处理输出损坏或时长不符，未继续混音。')
    CACHE.mkdir(parents=True,exist_ok=True)
    # Atomic cache publication; partial or cancelled output never becomes a hit.
    destination.replace(cached)
    ctx.update(label,high,'处理完成')
    record={'mode':'ai','model_sha256':MODEL_SHA256,'device':'CPU','cache_hit':False,'gain':details['gain'],'elapsed_seconds':details['elapsed_seconds']}
    ctx.record('audio_separated',source=str(source),cache_key=key,**record)
    return cached,record


def prepare_audio(cfg, meta, clips, duration, scratch, ctx):
    track = validate_tracks(cfg,meta)
    ctx.update('提取入选片段声音',51)
    game = scratch/'game-original.wav'
    music = scratch/'music-original.wav' if cfg['music'] else None
    def game_chunks():
        for i,clip in enumerate(clips):
            ctx.update('提取入选片段声音',51+3*i/len(clips),f'{i+1} / {len(clips)}')
            if not meta['audio_tracks']:
                yield b'\0'*(round(clip['duration']*SAMPLE_RATE)*4)
            elif 'playback_rate' in clip:
                yield pcm_segment(cfg['video'], clip['start'], clip['duration'], track, ctx,
                                  source_duration=clip['source_duration'], playback_rate=clip['playback_rate'])
            else:
                yield pcm_segment(cfg['video'],clip['start'],clip['duration'],track,ctx)
    write_pcm(game,game_chunks())
    if music is not None:
        write_pcm(music,[pcm_segment(cfg['music'],cfg['music_start'],duration,0,ctx)])
    report={'game':{'mode':cfg['voice_mode'],'audio_track':track if meta['audio_tracks'] else None},'music':{'mode':cfg['music_voice_mode'] if music is not None else 'none'}}
    warnings=[]
    if cfg['voice_mode']=='reduce' and meta['audio_tracks']:
        game,details=reduce_voice(game,scratch/'game-clean.wav',ctx,'AI 减弱录像人声',55,65)
        report['game'].update(details)
        warnings.append('已对录像音轨进行 AI 人声分离；说话声可能残留，枪声、环境声或游戏角色语音可能受影响，请试听。')
    elif cfg['voice_mode']=='game_track':
        warnings.append(f'已使用原片第 {track+1} 条音轨；请确认该轨只包含游戏声，工具不会自动判断音轨内容。')
    elif cfg['voice_mode']=='reduce':
        report['game']['skipped']='no_audio'
    if music is not None and cfg['music_voice_mode']=='instrumental':
        music,details=reduce_voice(music,scratch/'music-clean.wav',ctx,'AI 提取 BGM 伴奏',65,74)
        report['music'].update(details)
        warnings.append('BGM 已经 AI 提取伴奏，可能仍有少量人声或乐器损失。')
    ctx.record('audio_ready',audio_processing=report)
    return game,music,report,warnings


def mix_and_mux(concat, game, music, impacts, duration, cfg, destination, ctx):
    inputs=['-f','concat','-safe','0','-i',concat,'-i',game]
    filters=[f'[1:a]volume={cfg["game_volume"]}[game]']
    sources='[game]'
    impact_index=2
    if music is not None:
        inputs += ['-i',music]
        music_duration = min(duration, cfg.get('music_play_duration', duration))
        fade = min(.5, music_duration)
        fade_start = music_duration - fade
        filters.append(f'[2:a]atrim=duration={music_duration},asetpts=PTS-STARTPTS,volume={cfg["music_volume"]},afade=t=in:d=0.15,afade=t=out:st={fade_start:.9f}:d={fade:.9f}[music]')
        sources += '[music]'
        impact_index=3
    inputs += ['-i',impacts]
    finish = f',afade=t=out:st={max(0., duration-.32):.6f}:d=0.32' if cfg.get('effect_preset') in ('fight_story', 'fast_finish') else ''
    filters.append(f'{sources}[{impact_index}:a]amix=inputs={impact_index}:duration=first:normalize=0,alimiter=limit=0.95:level=0:latency=1{finish}[a]')
    run(ffmpeg_args()+inputs+['-filter_complex',';'.join(filters),'-map','0:v:0','-map','[a]','-c:v','copy','-c:a','aac','-b:a','192k','-ar','48000','-ac','2','-t',str(duration),'-movflags','+faststart',destination],ctx,900)
