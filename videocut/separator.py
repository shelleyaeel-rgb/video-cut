"""Small NumPy/OpenCV adapter for the UVR MDX vocals model.

The MDX tensor layout and parameters follow UVR. No model code is downloaded
or executed at runtime; inference uses a pinned ONNX graph on the CPU.
See docs/AUDIO.md for the upstream sources and limitations.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import tempfile
import time
import wave

import numpy as np

from .audio_model import COMPENSATE, DIM_F, DIM_T, HOP, N_FFT, SAMPLE_RATE, require_model


class Spectrogram:
    def __init__(self, n_fft=N_FFT, hop=HOP, bins=DIM_F):
        self.n_fft, self.hop, self.bins = n_fft, hop, bins
        self.window = np.hanning(n_fft+1)[:-1].astype(np.float32)

    def encode(self, audio):
        padded = np.pad(audio, ((0,0),(self.n_fft//2,self.n_fft//2)), mode='reflect')
        frames = np.lib.stride_tricks.sliding_window_view(padded, self.n_fft, axis=-1)[:, ::self.hop]
        spectrum = np.fft.rfft(frames*self.window, axis=-1).transpose(0,2,1)
        return np.ascontiguousarray(np.stack((spectrum.real,spectrum.imag), axis=1).reshape(1,4,spectrum.shape[1],spectrum.shape[2])[:, :, :self.bins], dtype=np.float32)

    def decode(self, tensor):
        channels = tensor.reshape(2,2,self.bins,-1)
        spectrum = channels[:,0] + 1j*channels[:,1]
        spectrum = np.pad(spectrum, ((0,0),(0,self.n_fft//2+1-self.bins),(0,0)))
        frames = np.fft.irfft(spectrum.transpose(0,2,1), n=self.n_fft, axis=-1).astype(np.float32)
        length = (frames.shape[1]-1)*self.hop+self.n_fft
        result = np.zeros((2,length), dtype=np.float32)
        weights = np.zeros(length, dtype=np.float32)
        for i in range(frames.shape[1]):
            start = i*self.hop
            result[:,start:start+self.n_fft] += frames[:,i]*self.window
            weights[start:start+self.n_fft] += self.window**2
        result /= np.maximum(weights, np.finfo(np.float32).tiny)
        return result[:,self.n_fft//2:-self.n_fft//2]


def separated_blocks(length, read_frames, infer, progress):
    """Overlap-add the model's predictions and emit finalized samples in order."""
    transform = Spectrogram()
    chunk = HOP*(DIM_T-1)
    trim = N_FFT//2
    core = chunk-2*trim
    step = core//2
    vocals = np.zeros((2,core), dtype=np.float32)
    weights = np.zeros(core, dtype=np.float32)
    window = np.hanning(core+2)[1:-1].astype(np.float32)
    starts = range(0,length,step)
    for index,start in enumerate(starts):
        left = max(0, start - trim)
        right = min(length, start - trim + chunk)
        prefix = left - (start - trim)
        block = np.zeros((2,chunk), dtype=np.float32)
        block[:, prefix:prefix + right - left] = read_frames(left, right - left)
        if np.any(block):
            spectrum = transform.encode(block)
            spectrum[:,:,:3] = 0
            predicted = infer(spectrum)
            if predicted.shape != spectrum.shape or not np.isfinite(predicted).all():
                raise RuntimeError('人声模型返回了无效结果。')
            wave_prediction = transform.decode(predicted)[:,trim:trim+core]
            vocals += wave_prediction * window
        weights += window
        count = min(step, length-start)
        yield block[:,trim:trim+count] - COMPENSATE * (vocals[:,:count] / weights[:count])
        # Predictions from the next window can only affect samples beyond step.
        vocals[:,:core-step] = vocals[:,step:]
        vocals[:,core-step:] = 0
        weights[:core-step] = weights[step:]
        weights[core-step:] = 0
        progress(index+1,len(starts))


def separate_array(mix, infer, progress=lambda done,total: None):
    if mix.ndim != 2 or mix.shape[0] != 2 or mix.shape[1] == 0 or not np.isfinite(mix).all():
        raise ValueError('人声模型输入必须是有效的双声道音频。')
    blocks = separated_blocks(mix.shape[1], lambda start,count: mix[:,start:start+count], infer, progress)
    return np.concatenate(list(blocks), axis=1)


def save_progress(path, **fields):
    partial = path.with_suffix('.partial.json')
    partial.write_text(json.dumps(fields), encoding='utf-8')
    # Windows may briefly deny replacement while the parent is reading progress.
    for attempt in range(10):
        try:
            partial.replace(path)
            return
        except PermissionError:
            if attempt == 9:
                raise
            time.sleep(.01)


def separate_wave(source_path, destination, infer, progress):
    with wave.open(str(source_path), 'rb') as source:
        if source.getframerate() != SAMPLE_RATE or source.getnchannels() != 2 or source.getsampwidth() != 2:
            raise ValueError('分离输入需要 44.1 kHz 双声道 PCM16 WAV。')
        length = source.getnframes()
        if not length:
            raise ValueError('需要有声音的片段。')

        def read_frames(start, count):
            source.setpos(start)
            data = source.readframes(count)
            if len(data) != count * 4:
                raise ValueError('分离输入音频不完整。')
            return np.frombuffer(data, '<i2').reshape(-1,2).T.astype(np.float32) / 32768

        # Spool float samples to disk to apply a single anti-clipping gain to
        # the whole recording, without holding the recording in memory.
        with tempfile.TemporaryFile(dir=destination.parent) as spool:
            peak = 0.
            for block in separated_blocks(length, read_frames, infer, progress):
                peak = max(peak, float(np.max(np.abs(block))))
                spool.write(block.T.astype('<f4').tobytes())
            gain = min(1., .99/max(peak,1e-8))
            spool.seek(0)
            partial = destination.with_suffix('.partial.wav')
            with wave.open(str(partial), 'wb') as dest:
                dest.setparams((2,2,SAMPLE_RATE,length,'NONE','not compressed'))
                while data := spool.read(1024 * 1024):
                    samples = np.frombuffer(data, '<f4')
                    pcm = (np.clip(samples * gain, -1, 1) * 32767).astype('<i2')
                    dest.writeframesraw(pcm.tobytes())
            partial.replace(destination)
    return gain


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument('source', type=Path)
    parser.add_argument('destination', type=Path)
    parser.add_argument('progress', type=Path)
    args = parser.parse_args(argv)
    started = time.perf_counter()
    model = require_model(verify=True)
    save_progress(args.progress, done=0, total=1, phase='loading')
    import cv2
    cv2.setNumThreads(2)
    network = cv2.dnn.readNetFromONNX(str(model))
    network.setPreferableBackend(cv2.dnn.DNN_BACKEND_OPENCV)
    network.setPreferableTarget(cv2.dnn.DNN_TARGET_CPU)
    def infer(value):
        network.setInput(value)
        return network.forward()
    gain = separate_wave(args.source, args.destination, infer,
                         lambda done,total:save_progress(args.progress,done=done,total=total,phase='separating'))
    save_progress(args.progress,done=1,total=1,phase='complete',gain=gain,elapsed_seconds=round(time.perf_counter()-started,3))


if __name__ == '__main__':
    main()
