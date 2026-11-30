'use strict';

// Recording owns its lifecycle; export/preview jobs use the existing task API.
(() => {
  let capabilities = null, sources = [], current = {state:'idle',busy:false};
  let selected = null, checked = new Set(), projectJob = null, pending = false;
  let projectVersion = 0, previewVersion = 0, wasBusy = false;
  let resultMedia = '', initialSources = true, loadingSources = false;
  let review = null;
  const reviewSeconds = 30;
  const states = {idle:'等待录制',waiting_window:'等待切回三角洲',starting:'正在准备',recording:'正在录制',stopping:'正在停止',finalizing:'保存与检查',processing:'正在自动成片',ready:'已保存',interrupted:'录制中断',failed:'启动失败',created:'准备中',cancelled:'已取消等待'};
  const detectionStates = {idle:'等待录制',warming:'识别准备中',running:'自动标记已开启',ready:'自动标记已就绪',complete:'标记已保存',incomplete:'有未完成识别区间',needs_rescan:'有待补查区间',degraded:'自动标记有缺口',failed:'自动标记不可用',disabled:'仅手动标记',stopped:'识别已结束'};

  function workspace(recording) {
    $('recording-workspace').hidden = !recording;
    $('import-workspace').hidden = recording;
    $('show-recording').className = recording ? 'primary' : 'secondary';
    $('show-import').className = recording ? 'secondary' : 'primary';
    if (!recording) { $('auto-montage-video').pause(); $('project-preview').pause(); }
  }
  $('show-recording').addEventListener('click', () => workspace(true));
  $('show-import').addEventListener('click', () => workspace(false));
  $('demo').addEventListener('click', () => workspace(false));

  function captureSource() {
    const index=$('capture-source').value;
    return index==='' ? null : sources[Number(index)];
  }

  function controls() {
    const busy = current.busy || !!projectJob || pending;
    const waiting = current.state==='waiting_window';
    const source = captureSource();
    recordingBusy = busy;
    setBusy(!!activeJob);
    $('start-recording').disabled = busy || !!activeJob || !capabilities?.available || !source;
    $('stop-recording').disabled = pending || !current.busy || !['waiting_window','starting','recording'].includes(current.state);
    $('stop-recording').textContent = waiting ? '取消等待' : '结束录制';
    $('mark-recording').disabled = current.state !== 'recording';
    ['capture-source','capture-audio','capture-fps','capture-detect','capture-auto-montage'].forEach(id => $(id).disabled=busy || !!activeJob);
    $('refresh-capture-sources').disabled = busy || !!activeJob || loadingSources;
    const hint = $('fullscreen-hint');
    hint.hidden = !waiting && (busy || source?.kind!=='game');
    const instruction = waiting ? '请切回三角洲。游戏窗口回到前台后会自动开始录制。' : '点「开始录制」后切回三角洲，游戏窗口回到前台后才开始录制。';
    if (!hint.hidden && hint.textContent!==instruction) hint.textContent=instruction;
    $('capture-montage-settings').hidden = !$('capture-auto-montage').checked;
    ['capture-music','pick-capture-music','capture-target','capture-color-filter','capture-effect-preset','capture-motion-blur'].forEach(id => $(id).disabled=busy || !!activeJob || !$('capture-auto-montage').checked);
    refreshDefaultButtons();
    const editable = selected?.state==='ready' && !busy && !activeJob;
    ['save-project-selection','add-project-marker','export-collection','prepare-montage','rescan-recording','project-pre','project-post','project-marker-time','review-position','review-from-time','missed-event-type'].forEach(id=>$(id).disabled=!editable);
    $('review-prev').disabled=!editable || !review || review.start<=0;
    $('review-next').disabled=!editable || !review || review.end>=selected?.source?.metadata?.duration;
    const video=$('project-preview');
    $('mark-missed-frame').disabled=!editable || !review || !(video.readyState>=2) || video.seeking || !$('missed-event-type').value;
    $('recover-recording').disabled=busy || !!activeJob;
    document.querySelectorAll('.project-marker input,.project-marker button').forEach(node=>node.disabled=!editable);
  }

  function renderStatus(status) {
    current = status;
    if(status.busy)wasBusy=true;
    $('recording-state').textContent = states[status.state] || status.state;
    $('recording-clock').textContent = clock(status.elapsed_seconds || 0);
    $('recording-marker-count').textContent = status.marker_count || 0;
    $('recording-detection-state').textContent = detectionStates[status.detection_state] || status.detection_state || '';
    $('recording-hotkey').textContent = status.state==='recording' ? (status.hotkey ? 'Ctrl + Alt + F8 · 手动标记' : '快捷键尚未就绪，可使用添加标记按钮') : status.busy ? '' : '录制时可用 Ctrl + Alt + F8 标记';
    const stats=status.stats || {};
    $('recording-health').textContent = [stats.encoder ? `编码 ${stats.encoder}` : '',status.gap_count ? `${status.gap_count} 处检测缺口` : ''].filter(Boolean).join(' · ');
    const warning=[status.error,...(status.warnings || [])].filter(Boolean).join('\n');
    $('recording-warning').hidden=!warning;$('recording-warning').textContent=warning;
    const processing = status.state==='processing';
    $('auto-montage-processing').hidden=!processing;
    if (processing) {
      const {stage, progress=0, detail} = status.auto_montage || {};
      $('auto-montage-stage').textContent=stage || '正在自动成片';
      $('auto-montage-progress').value=progress;
      $('auto-montage-percent').textContent=`${Math.round(progress)}%`;
      $('auto-montage-detail').textContent=detail || '';
    }
    controls();
  }

  async function refreshSources() {
    if (loadingSources) return;
    initialSources=false; loadingSources=true;
    controls();
    try {
      const response=await api('/api/recording/sources'), previous=captureSource();
      sources=response.sources || [];
      $('capture-source').replaceChildren(new Option('请选择录制来源', ''));
      sources.forEach((source,index)=>$('capture-source').add(new Option(`${source.kind==='monitor'?'显示器 · ':''}${source.name || source.title || source.id}`,String(index))));
      const matching=previous?sources.findIndex(source=>source.kind===previous.kind && source.id===previous.id):-1;
      $('capture-source').value=matching>=0?String(matching):'';
    } finally { loadingSources=false; controls(); }
  }

  async function refreshSessions() {
    const response=await api('/api/recordings');
    $('recording-sessions').replaceChildren();
    if(!response.sessions?.length){const p=document.createElement('p');p.className='hint';p.textContent='还没有录制记录。';$('recording-sessions').append(p);return [];}
    response.sessions.forEach(session=>{
      const button=document.createElement('button');button.type='button';button.className='secondary'+(selected?.id===session.id?' selected':'');
      const date=new Date(session.created_at).toLocaleString('zh-CN',{hour12:false});
      button.textContent=`${date}\n${states[session.state] || session.state} · ${session.markers?.length ?? session.marker_count ?? 0} 处标记`;
      button.addEventListener('click',safe(()=>loadProject(session.id)));$('recording-sessions').append(button);
    });
    return response.sessions;
  }

  function restoreCapturePreset(preset) {
    if (preset===undefined) return;
    $('capture-auto-montage').checked=preset!==false;
    if (preset && typeof preset==='object') {
      $('capture-music').value=preset.music || '';
      $('capture-target').value=preset.target ?? 90;
      $('capture-color-filter').value=preset.color_filter || 'original';
    }
  }

  function capturePreset() {
    if (!$('capture-auto-montage').checked) return false;
    const target=Number($('capture-target').value);
    if (!Number.isFinite(target) || target<5 || target>120) {
      $('capture-montage-settings').open=true;
      throw new Error('自动成片目标时长须在 5 至 120 秒之间。');
    }
    return {music:$('capture-music').value.trim(), target,
      effect_preset:$('capture-effect-preset').value, color_filter:$('capture-color-filter').value,
      motion_blur:$('capture-motion-blur').value};
  }

  function renderMontageResult(montage) {
    const panel=$('auto-montage-result'), video=$('auto-montage-video'), download=$('download-auto-montage');
    panel.hidden=!montage || montage.state==='pending';
    const mediaId=montage?.media_id || '';
    if (mediaId!==resultMedia) {
      video.pause();
      if (mediaId) {
        video.src=mediaUrl(mediaId);
        download.href=mediaUrl(mediaId);
      } else {
        video.removeAttribute('src');
        video.load();
        download.removeAttribute('href');
      }
      resultMedia=mediaId;
    }
    video.hidden=download.hidden=!mediaId;
    if (panel.hidden) return;
    const details=[];
    if (montage.state==='complete' && mediaId) {
      details.push(['已生成', Number.isFinite(montage.duration) ? clock(montage.duration) : '',
        Number.isInteger(montage.clip_count) ? `${montage.clip_count} 个片段` : ''].filter(Boolean).join(' · '));
    }
    if (montage.message) details.push(montage.message);
    if (['failed','interrupted','empty'].includes(montage.state)) details.push('可在下方调整标记，再点“选择音乐与特效”重新导出。');
    $('auto-montage-summary').textContent=details.concat(montage.warnings || []).join('\n');
    $('auto-montage-output').textContent=montage.output || '';
    $('auto-montage-output').hidden=!montage.output;
  }

  async function loadProject(id, keepReview=false) {
    const version=++projectVersion;
    const project=await api(`/api/recording/project?id=${encodeURIComponent(id)}`);
    if(version!==projectVersion)return;
    selected=project;checked=new Set(project.selection || []);previewVersion++;
    if(!keepReview || review?.sessionId!==id){
      review=null;
      $('project-preview').pause();$('project-preview').hidden=true;
      $('review-feedback').hidden=true;$('missed-event-type').value='';
      $('missed-feedback-status').textContent='';
      setReviewTime(0);
      $('project-preview-label').textContent='可从整局原片的任意位置回看，每次载入最多 30 秒。';
    }
    $('collection-video').pause();$('collection-result').hidden=true;
    renderProject();
  }

  function renderProject() {
    $('recording-project').hidden=!selected;
    if(!selected)return;
    renderMontageResult(selected.auto_montage);
    $('project-state').textContent=states[selected.state] || selected.state;
    $('project-source').textContent=selected.source?.path || selected.source_path || '';
    const duration=selected.source?.metadata?.duration;
    $('review-position').max=$('project-marker-time').max=Math.max(0,(duration || 0)-.001);
    $('project-summary').textContent=`${duration ? `原片 ${clock(duration)} · `:''}${selected.markers.length} 处标记 · 已选 ${checked.size} 处${selected.coverage?.length ? `\n有 ${selected.coverage.length} 处检测缺口记录，可补查整段提示区。`:''}`;
    if(selected.rescan_summary?.selection_required)$('project-summary').textContent+=`\n补查新增 ${selected.rescan_summary.new_unselected} 处未勾选标记，请核对后选择。`;
    const feedback=selected.rescan_summary?.feedback;
    if(feedback?.samples>0){
      const types=Object.entries(feedback.by_type || {}).map(([type,result])=>`${typeLabels[type] || type} ${result.matched}/${result.samples}`);
      $('project-summary').textContent+=`\n上次补查对照了 ${feedback.samples} 个人工样本，识别命中 ${feedback.matched} 个，仍漏 ${feedback.missed} 个。`;
      if(types.length)$('project-summary').textContent+=`\n各类命中数 / 样本数 · ${types.join('，')}`;
    }
    const learned=selected.rescan_summary?.learned_terms;
    if(learned?.length)$('project-summary').textContent+=`\n此次补查可用于后续录像的击败奖励词 · ${learned.join('、')}`;
    if(selected.warnings?.length)$('project-summary').textContent+='\n'+selected.warnings.join('\n');
    $('project-pre').value=selected.settings?.pre ?? 5;$('project-post').value=selected.settings?.post ?? 2;
    $('project-markers').replaceChildren();
    selected.markers.filter(marker=>marker.state!=='rejected').forEach(marker=>{
      const row=document.createElement('div');row.className='project-marker';
      const reviewed=marker.source==='manual' && marker.feedback==='missed';
      const label=document.createElement('label'), checkbox=document.createElement('input');checkbox.type='checkbox';checkbox.checked=checked.has(marker.event_id);
      checkbox.addEventListener('change',()=>{if(checkbox.checked)checked.add(marker.event_id);else checked.delete(marker.event_id);});
      const text=document.createElement('span');text.textContent=`${clock(marker.time)} · ${(marker.event_types || []).map(type=>typeLabels[type] || type).join(' / ') || '提示'}${reviewed?' · 人工补标':marker.source==='manual'?' · 手动':marker.state==='needs_review'?' · 待确认':marker.state==='candidate'?' · 候选':''}`;
      if (marker.classification==='npc') text.textContent+=' · 小兵';
      label.append(checkbox,text);row.append(label);
      const button=document.createElement('button');button.type='button';button.className='secondary';button.textContent='预览片段';
      button.addEventListener('click',safe(async()=>{
        const pre=Number($('project-pre').value),post=Number($('project-post').value),duration=selected.source.metadata.duration;
        const start=Math.max(0,marker.time-pre),end=Math.min(duration,Math.max(start+.2,marker.end+post));
        await runProjectJob('/api/recording/preview',{session_id:selected.id,start,end:Math.min(end,start+45)},'preview');
      }));row.append(button);
      if(reviewed){
        const withdraw=document.createElement('button');
        withdraw.type='button';withdraw.className='text-button';withdraw.textContent='撤回漏标样本';
        withdraw.addEventListener('click',safe(()=>withdrawFeedback(marker)));
        row.append(withdraw);
      }
      $('project-markers').append(row);
    });
    if(!selected.markers.length){const p=document.createElement('p');p.className='hint';p.textContent='暂无标记。可以回看整局补标，也可以补查整段提示区。';$('project-markers').append(p);}
    $('recover-recording').hidden=!['interrupted','failed'].includes(selected.state);
    controls();
  }

  async function saveSelection() {
    if(!selected)return;
    const id=selected.id,version=projectVersion;
    const result=await api('/api/recording/selection',{session_id:selected.id,selected_ids:[...checked],revision:selected.revision,pre:Number($('project-pre').value),post:Number($('project-post').value)});
    if(version!==projectVersion || selected?.id!==id)throw new Error('已切换录制工程，选择已保存；请在当前工程重新操作。');
    selected=result;checked=new Set(result.selection);renderProject();
  }

  async function saveChangedSelection() {
    const previous=selected.selection || [];
    if(previous.length!==checked.size || previous.some(id=>!checked.has(id)) ||
        Number($('project-pre').value)!==(selected.settings?.pre ?? 5) ||
        Number($('project-post').value)!==(selected.settings?.post ?? 2)) await saveSelection();
  }

  function setReviewTime(time) {
    $('project-marker-time').value=time;
    $('review-position').value=time;
    $('review-time').textContent=clock(time);
  }

  function typedReviewTime() {
    const value=$('project-marker-time').value, time=Number(value);
    if(String(value).trim()==='' || !Number.isFinite(time) || time<0 || time>=selected.source.metadata.duration)
      throw new Error('请输入整局原片范围内的秒数。');
    return time;
  }

  function reviewFrom(start,end=Math.min(selected.source.metadata.duration,start+reviewSeconds)) {
    if(end-start<1) {
      start=Math.max(0,end-1);
      end=Math.min(selected.source.metadata.duration,start+1);
    }
    return runProjectJob('/api/recording/preview',{session_id:selected.id,start,end},'preview');
  }

  async function addMarker(time, feedback) {
    const id=selected.id, version=projectVersion;
    pending=true;controls();
    try {
      await saveChangedSelection();
      const marker=await api('/api/recording/add-marker',{session_id:id,time,...feedback});
      if(version!==projectVersion)return;
      await loadProject(id,true);
      if(selected?.id!==id)return;
      if(feedback) {
        const label=feedback.event_type==='other'?'其他高光':typeLabels[feedback.event_type];
        const status=$('missed-feedback-status');
        if(marker.feedback==='missed' && marker.event_types?.includes(feedback.event_type)) {
          status.textContent=`已在原片 ${clock(time)} 保存「${label}」漏标。`;
          if(feedback.event_type!=='other')status.textContent+='点“补查整段提示区”核对画面提示。';
          if(['kill','headshot'].includes(feedback.event_type))status.textContent+='多次清晰出现的新击败奖励词可用于以后的录像。';
        } else {
          status.textContent='当前运行的旧版只保存了普通标记。请打开新版录制页后再保存漏标类型。';
        }
      }
      await refreshSessions();
    } finally { pending=false;controls(); }
  }

  async function withdrawFeedback(marker) {
    const version=projectVersion, id=selected.id;
    pending=true;controls();
    try {
      await saveChangedSelection();
      const result=await api('/api/recording/remove-feedback',{session_id:id,marker_id:marker.event_id});
      if(version!==projectVersion || selected?.id!==id)return;
      selected=result;checked=new Set(result.selection);
      renderProject();
      $('missed-feedback-status').textContent=`已撤回原片 ${clock(marker.time)} 的漏标样本。`;
      await refreshSessions();
    } finally {pending=false;controls();}
  }

  async function runProjectJob(route,body,kind) {
    if(projectJob || current.busy || activeJob)throw new Error('请先完成当前任务。');
    const version=++previewVersion;
    pending=true;controls();
    try {
      const job=await api(route,body);
      projectJob={id:job.id,kind,sessionId:body.session_id,previewVersion:version};
      $('project-job').hidden=false;$('project-job-progress').value=0;
      void pollProjectJob();
    } finally {pending=false;controls();}
  }

  async function pollProjectJob() {
    const task=projectJob;if(!task)return;
    try {
      const job=await api(`/api/job?id=${encodeURIComponent(task.id)}`);
      if(projectJob!==task)return;
      $('project-job-stage').textContent=job.stage;$('project-job-progress').value=job.progress;
      $('project-job-detail').textContent=job.detail || '';
      if(job.state==='running'){setTimeout(pollProjectJob,700);return;}
      projectJob=null;controls();
      if(job.state==='failed'){const error=new Error(job.error);error.taskId=job.id;throw error;}
      if(job.state==='cancelled')return;
      if(selected?.id!==task.sessionId)return;
      if(task.kind==='preview' && task.previewVersion===previewVersion){
        review={sessionId:task.sessionId,start:job.result.start,end:job.result.end};
        setReviewTime(review.start);
        const video=$('project-preview');
        video.pause();video.src=mediaUrl(job.result.media_id);video.load();video.hidden=false;
        $('review-feedback').hidden=false;$('missed-event-type').value='';
        $('project-preview-label').textContent=`原片 ${clock(review.start)}–${clock(review.end)}。在漏标提示出现时暂停，选择类型并保存。`;
        $('missed-feedback-status').textContent='';
        controls();
      } else if(task.kind==='collection'){
        $('collection-video').src=mediaUrl(job.result.media_id);$('collection-result').hidden=false;
        $('collection-summary').textContent=`${clock(job.result.duration)} · ${job.result.clips.length} 个片段 · ${job.result.selected_event_count} 处标记`;
        $('download-collection').href=mediaUrl(job.result.media_id);
      } else if(['recover','rescan'].includes(task.kind)){await loadProject(task.sessionId);await refreshSessions();}
    } catch(error){if(projectJob===task)projectJob=null;controls();showError(error);}
  }

  $('refresh-capture-sources').addEventListener('click',safe(refreshSources));
  $('capture-source').addEventListener('change',controls);
  $('capture-auto-montage').addEventListener('change',controls);
  $('pick-capture-music').addEventListener('click',safe(async()=>{
    pending=true;controls();
    try {
      const {path}=await api('/api/pick',{kind:'music'});
      if (path) $('capture-music').value=path;
    } finally {pending=false;controls();}
  }));
  $('refresh-recordings').addEventListener('click',safe(refreshSessions));
  $('start-recording').addEventListener('click',safe(async()=>{
    await startingPreferences;
    const source=captureSource();if(!source)throw new Error('请先选择录制来源。');
    pending=true;controls();
    try{await api('/api/recording/start',{source,audio:$('capture-audio').value==='system',fps:Number($('capture-fps').value),detect:$('capture-detect').checked,encoder:'auto',auto_montage:capturePreset()});renderStatus(await api('/api/recording'));await refreshSessions();}
    finally{pending=false;controls();}
  }));
  $('stop-recording').addEventListener('click',safe(async()=>renderStatus(await api('/api/recording/stop',{}))));
  $('mark-recording').addEventListener('click',safe(async()=>{await api('/api/recording/mark',{});renderStatus(await api('/api/recording'));}));
  $('save-project-selection').addEventListener('click',safe(saveSelection));
  $('review-position').addEventListener('input',()=>setReviewTime(Number($('review-position').value)));
  $('project-marker-time').addEventListener('input',()=>{
    const time=Number($('project-marker-time').value);
    $('review-position').value=time;$('review-time').textContent=clock(time);
  });
  $('review-from-time').addEventListener('click',safe(()=>reviewFrom(typedReviewTime())));
  $('review-prev').addEventListener('click',safe(()=>reviewFrom(Math.max(0,review.start-reviewSeconds),review.start)));
  $('review-next').addEventListener('click',safe(()=>reviewFrom(review.end)));
  $('add-project-marker').addEventListener('click',safe(()=>addMarker(typedReviewTime())));
  $('missed-event-type').addEventListener('change',controls);
  for(const event of ['loadeddata','seeking','seeked','emptied']) $('project-preview').addEventListener(event,controls);
  $('mark-missed-frame').addEventListener('click',safe(async()=>{
    const video=$('project-preview');
    video.pause();
    const time=Math.max(review.start,Math.min(review.start+video.currentTime,review.end-.001));
    await addMarker(time,{feedback:'missed',event_type:$('missed-event-type').value});
  }));
  $('export-collection').addEventListener('click',safe(async()=>{await saveSelection();await runProjectJob('/api/recording/generate',{session_id:selected.id,mode:'collection'},'collection');}));
  $('recover-recording').addEventListener('click',safe(()=>runProjectJob('/api/recording/recover',{session_id:selected.id},'recover')));
  $('rescan-recording').addEventListener('click',safe(async()=>{await saveChangedSelection();await runProjectJob('/api/recording/rescan',{session_id:selected.id},'rescan');}));
  $('cancel-project-job').addEventListener('click',safe(async()=>{if(projectJob)await api('/api/cancel',{id:projectJob.id});}));
  async function prepareMontage(fromImport=false) {
    if(!fromImport && recordingMontage?.id!==selected.id) {
      $('effect-preset').value=selected.settings?.effect_preset || defaultEffectPreset;
      if(selected.settings?.effect_preset) changedPresets.add('effect-preset');
      else changedPresets.delete('effect-preset');
    }
    recordingMontage=selected;
    const preset=selected.options?.auto_montage;
    if (!fromImport && preset && typeof preset==='object') {
      $('music').value=preset.music || '';
      $('target').value=preset.target ?? 90;
      $('color-filter').value=preset.color_filter || 'original';
      $('music-info').textContent=preset.music ? '已载入本次录制的背景音乐。' : '';
      musicSettings();
    }
    $('video').value=selected.source.path;invalidateTest();
    if (fromImport) clearImportedRecording();
    else await inspect('video');
    $('recording-montage-note').hidden=false;$('recording-montage-note').textContent=`使用录制工程的 ${checked.size} 处已选标记，可直接选择音乐和特效，不必重新扫描。`;
    $('profile-test-panel').hidden=true;$('generation-hint').textContent='从已选高光按目标时长精选，并直接读取原片生成混剪。';
    workspace(false);
    applyEffectPreset(true);
    refreshDefaultButtons();
  }
  $('prepare-montage').addEventListener('click',safe(async()=>{
    await startingPreferences;
    await saveSelection();
    await prepareMontage();
  }));
  $('use-recording-markers').addEventListener('click',safe(async()=>{
    const match=importedRecording;
    if (!match || match.path!==$('video').value.trim() || recordingMontage || $('use-recording-markers').disabled) return;
    pending=true;controls();
    try {
      await startingPreferences;
      if (selected?.state==='ready') await saveChangedSelection();
      if (selected?.id!==match.id) await loadProject(match.id);
      if (match!==importedRecording || match.path!==$('video').value.trim() || importRequestPending || activeJob || projectJob || current.busy) return;
      if (selected?.id!==match.id || selected.state!=='ready') throw new Error('录制工程已变化，请重新选择原片。');
      if (checked.size) await prepareMontage(true);
      else workspace(true);
    } finally {pending=false;controls();}
  }));

  async function tick() {
    if(appClosing)return;
    try {
      const status=await api('/api/recording');renderStatus(status);
      if (initialSources && capabilities?.available && !status.busy && !projectJob && !activeJob) void refreshSources().catch(showError);
      if(wasBusy && !status.busy){await refreshSessions();if(status.session_id && status.state!=='cancelled')await loadProject(status.session_id);}
      wasBusy=status.busy;
      if(!status.busy && !projectJob && activeJob)workspace(false);
    } catch(error){$('recording-warning').hidden=false;$('recording-warning').textContent=`录制状态暂时无法读取：${error.message}。请保持程序运行后重试。`;}
    finally{setTimeout(tick,1500);}
  }
  async function init() {
    try{
      capabilities=await api('/api/recording/capabilities');
      $('recording-availability').textContent=capabilities.available?'录制组件已就绪 · 原片与标记保存在本机':`录制组件未就绪：${capabilities.reason || ''}。安装命令：${capabilities.install_command || '.venv\\Scripts\\python.exe scripts\\download_capture.py'}。导入剪辑仍可使用。`;
      const sessions=await refreshSessions(), latest=sessions[0];
      const previousPreset=sessions.find(session=>session.options?.auto_montage)?.options.auto_montage;
      restoreCapturePreset(previousPreset);
      if (latest?.options?.auto_montage===false) $('capture-auto-montage').checked=false;
      controls();
      if (latest?.auto_montage && latest.state==='ready' && latest.auto_montage.state!=='pending' && !projectVersion) await loadProject(latest.id);
      const state=await api('/api/state');
      if(state.active && (state.active_kind?.startsWith('recording_') || state.active_recording_mode==='collection')){
        const job=await api(`/api/job?id=${encodeURIComponent(state.active)}`);
        if(job.recording_session_id){await loadProject(job.recording_session_id);projectJob={id:job.id,kind:job.recording_mode==='collection'?'collection':job.kind.replace('recording_',''),sessionId:job.recording_session_id,previewVersion:++previewVersion};$('project-job').hidden=false;void pollProjectJob();}
      }
    }catch(error){$('recording-availability').textContent=`录制组件检查失败：${error.message}`;}
    void tick();
  }
  void init();
})();
