// Run with: node --test tests/test_recording_frontend.cjs
const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const {randomUUID} = require('node:crypto');
const appCode = fs.readFileSync(path.join(__dirname, '../web/app.js'), 'utf8');
const recordingCode = fs.readFileSync(path.join(__dirname, '../web/recording.js'), 'utf8');
const markup = fs.readFileSync(path.join(__dirname, '../web/index.html'), 'utf8');
const autoMontageChecked = /<input\b(?=[^>]*\bid="capture-auto-montage")[^>]*\bchecked\b[^>]*>/i.test(markup);
const settle = async () => { await new Promise(setImmediate); await new Promise(setImmediate); };
const copy = value => JSON.parse(JSON.stringify(value));
const deferred = () => { let resolve; const promise = new Promise(done => { resolve = done; }); return {promise, resolve}; };

function project(id='project-a', overrides={}) {
  return {id, state:'ready', created_at:'2026-10-08T12:00:00Z', revision:4,
    source:{path:`C:/recordings/${id}/source.mkv`, metadata:{duration:80,width:1920,height:1080,audio_tracks:[{index:0,title:'system'}]}},
    markers:[{event_id:`${id}-marker`, time:12,end:13,event_types:['kill'],state:'confirmed',source:'realtime'}],
    selection:[`${id}-marker`], settings:{pre:5,post:2}, coverage:[], ...overrides};
}

function page({sessions=[project()], status={state:'idle',busy:false}, onRequest, storage=new Map(), preferences={}}={}) {
  const nodes = new Map(), requests = [], timers = new Map();
  const defaults = {'voice-mode':'keep','music-voice-mode':'keep','scan-scope':'all',
    'capture-audio':'system','capture-fps':'60','project-pre':'5','project-post':'2',
    'capture-color-filter':'original','capture-effect-preset':'fast_finish','capture-target':'90','color-filter':'original',
    'capture-motion-blur':'off','motion-blur':'off',
    'target':'90','strength':'.5','game-volume':'.65','music-volume':'.65','threshold':'.82',
    'audio-track':'0','encoder':'cpu','effect-preset':'fast_finish'};
  let nextTimer=0;
  function node(id, tag='div') {
    if (!nodes.has(id)) {
      const handlers = {}, callbacks = {};
      nodes.set(id, {id,tagName:tag.toUpperCase(),value:defaults[id] ?? '', textContent:'',hidden:true,
        disabled:false,checked:id==='capture-detect' || (id==='capture-auto-montage' && autoMontageChecked),
        children:[],handlers,paused:0,
        addEventListener(name, fn) { (callbacks[name] ||= []).push(fn); handlers[name] = async event => {
          for (const callback of callbacks[name]) await callback(event || {target:this});
        }; },
        append(...children) { this.children.push(...children); },
        replaceChildren(...children) { this.children=[...children]; if (this.id==='capture-source') this.value=children[0]?.value ?? ''; },
        add(child) { this.children.push(child); }, after() {}, getContext() {return {};}, pause() {this.paused++;},
        removeAttribute(name) { delete this[name]; }, load() {}
      });
    }
    return nodes.get(id);
  }
  const descendants = root => root.children.flatMap(child => [child,...descendants(child)]);
  const response = (body, statusCode=200) => ({status:statusCode,ok:statusCode<400,json:async()=>copy(body)});
  const context=vm.createContext({
    document:{getElementById:node, querySelector:()=>({content:'test-token'}),
      createElement:tag=>node(randomUUID(),tag), createTextNode:text=>({textContent:text,children:[]}),
      querySelectorAll:()=>descendants(node('project-markers')).filter(item=>['INPUT','BUTTON'].includes(item.tagName))},
    window:{addEventListener(){}}, sessionStorage:{getItem:key=>storage.get(key),setItem:(key,value)=>storage.set(key,value)},
    crypto:{randomUUID},Option:function(text,value){this.textContent=text;this.value=value;this.children=[];},
    setInterval(){},setTimeout(fn,delay){const id=++nextTimer;timers.set(id,{fn,delay});return id;},
    clearTimeout(id){timers.delete(id);},AbortSignal,
    fetch:async (route, options) => {
      const body=options?.body ? JSON.parse(options.body) : null;
      requests.push({route,body});
      if(route==='/api/state')return response({profiles:[{id:'delta-auto',name:'Delta',kind:'delta_auto',templates:[]}],
        auto_detection:{available:true},active:null,version:'0.4.0',desktop:true,logs:{write_error:false},audio:{ready:true}});
      if(route==='/api/preferences') {if(body)Object.assign(preferences,body);return response(preferences);}
      if(route==='/api/update')return response({state:'idle',supported:true});
      if(route==='/api/client-error')return response({ok:true,logs:{write_error:false}});
      if(onRequest){const value=await onRequest(route,body);if(value!==undefined)return response(value);}
      if(route==='/api/recording/capabilities')return response({available:true});
      if(route==='/api/recordings')return response({sessions});
      if(route==='/api/recording')return response(status);
      if(route==='/api/recording/sources')return response({sources:[{kind:'window',id:'server-window',name:'Delta',width:1920,height:1080}]});
      if(route.startsWith('/api/recording/project?')){
        const id=new URL(route,'http://local').searchParams.get('id');return response(sessions.find(item=>item.id===id));
      }
      if(route==='/api/recording/selection'){
        const found=sessions.find(item=>item.id===body.session_id);
        found.selection=body.selected_ids;found.settings={pre:body.pre,post:body.post};found.revision++;
        return response(found);
      }
      if(route==='/api/probe')return response({duration:80,width:1920,height:1080,audio_tracks:[{index:0,title:'system'}]});
      throw new Error('Unexpected test request: '+route);
    }
  });
  vm.runInContext(appCode,context,{filename:'web/app.js'});
  vm.runInContext(recordingCode,context,{filename:'web/recording.js'});
  return {node,requests,storage,context,timers,
    async click(id){const item=typeof id==='string'?node(id):id;if(!item.disabled)await item.handlers.click?.();await settle();},
    async tick(delay=1500){const item=[...timers].find(([,value])=>value.delay===delay);assert.ok(item,`No ${delay} ms timer`);timers.delete(item[0]);await item[1].fn();await settle();},
    async open(index=0){await this.click(node('recording-sessions').children[index]);},
    async chooseSource(){await this.click('refresh-capture-sources');node('capture-source').value='0';await node('capture-source').handlers.change();}
  };
}

test('reload reads server recording status and restores the active controls without restarting capture',async()=>{
  const status={state:'recording',busy:true,session_id:'project-a',elapsed_seconds:45,marker_count:7,hotkey:true};
  const p=page({status});await settle();
  assert.equal(p.node('stop-recording').disabled,false);
  assert.equal(p.node('mark-recording').disabled,false);
  assert.equal(p.node('start-recording').disabled,true);
  assert.equal(p.node('generate').disabled,true);
  assert.equal(Number(p.node('recording-marker-count').textContent),7);
  assert.equal(p.requests.filter(item=>item.route==='/api/recording/start').length,0);
  assert.equal(p.requests.filter(item=>item.route==='/api/recording/sources').length,0);
});

const fullscreenGame = {kind:'game',id:'delta-force',name:'三角洲行动（独占全屏）'};
const mainDisplay = {kind:'monitor',id:'main',name:'Primary'};

test('idle source list keeps the explicit fullscreen choice available when the game window disappears',async()=>{
  const status={state:'idle',busy:false};
  const window={kind:'window',id:'visible-game',name:'三角洲行动'};
  let sources=[fullscreenGame,window,mainDisplay];
  const p=page({status,onRequest:(route)=>{
    if(route==='/api/recording/sources')return {sources};
    if(route==='/api/recording/start'){
      Object.assign(status,{state:'waiting_window',busy:true,session_id:'armed'});
      return status;
    }
  }});
  await settle();
  assert.equal(p.node('capture-source').children[1].textContent,fullscreenGame.name);
  assert.equal(p.node('start-recording').disabled,true);
  p.node('capture-source').value='0';
  await p.node('capture-source').handlers.change();
  assert.equal(p.node('fullscreen-hint').hidden,false);
  sources=[mainDisplay,fullscreenGame];
  await p.click('refresh-capture-sources');
  assert.equal(p.node('capture-source').value,'1');
  await p.click('start-recording');
  assert.deepEqual(p.requests.find(item=>item.route==='/api/recording/start').body.source,fullscreenGame);
  assert.equal(p.node('recording-state').textContent,'等待切回三角洲');
  assert.equal(p.node('mark-recording').disabled,true);
  assert.equal(p.node('stop-recording').textContent,'取消等待');
  assert.equal(p.node('start-recording').disabled,true);
  Object.assign(status,{state:'recording',elapsed_seconds:1});await p.tick();
  assert.equal(p.node('stop-recording').textContent,'结束录制');
  assert.equal(p.node('mark-recording').disabled,false);
  assert.equal(p.node('fullscreen-hint').hidden,true);
});

test('reopening a waiting recording allows cancellation without selecting or opening an empty project',async()=>{
  const status={state:'waiting_window',busy:true,session_id:'armed'};
  const p=page({status,onRequest:(route)=>{
    if(route==='/api/recording/stop'){Object.assign(status,{state:'cancelled',busy:false});return status;}
  }});await settle();
  assert.equal(p.node('stop-recording').disabled,false);
  assert.equal(p.node('fullscreen-hint').hidden,false);
  assert.match(p.node('fullscreen-hint').textContent,/切回三角洲/);
  assert.equal(p.requests.some(item=>item.route==='/api/recording/sources'),false);
  await p.click('stop-recording');await p.tick();
  assert.equal(p.node('stop-recording').disabled,true);
  assert.equal(p.node('recording-state').textContent,'已取消等待');
  assert.equal(p.requests.some(item=>item.route==='/api/recording/project?id=armed'),false);
  assert.equal(p.requests.some(item=>item.route==='/api/recording/start'),false);
});

test('a game capture failure shows the server reason without selecting the display',async()=>{
  const status={state:'waiting_window',busy:true,session_id:'armed'};
  const p=page({status,sessions:[project('armed',{state:'failed'})],
    onRequest:route=>route==='/api/recording/sources' ? {sources:[fullscreenGame,mainDisplay]} : undefined});
  await settle();
  const reason='游戏窗口恢复了，但未收到游戏画面。';
  Object.assign(status,{state:'failed',busy:false,error:reason});await p.tick();
  assert.equal(p.node('recording-warning').hidden,false);
  assert.ok(p.node('recording-warning').textContent.includes(reason));
  assert.equal(p.node('capture-source').value,'');
  assert.equal(p.requests.some(item=>item.route==='/api/recording/start'),false);
});

test('server selection, padding and original source survive refresh and reopening the project',async()=>{
  const sessions=[project()];
  const p=page({sessions});await settle();await p.open();
  const checkbox=p.node('project-markers').children[0].children[0].children[0];
  checkbox.checked=false;await checkbox.handlers.change();
  p.node('project-pre').value='8';p.node('project-post').value='3';
  await p.click('save-project-selection');
  const saved=p.requests.find(item=>item.route==='/api/recording/selection').body;
  assert.deepEqual(saved,{session_id:'project-a',selected_ids:[],revision:4,pre:8,post:3});
  const refreshed=page({sessions,storage:p.storage});await settle();await refreshed.open();
  assert.equal(refreshed.node('project-markers').children[0].children[0].children[0].checked,false);
  assert.equal(Number(refreshed.node('project-pre').value),8);
  assert.equal(refreshed.node('project-source').textContent,sessions[0].source.path);
  assert.equal(refreshed.node('export-collection').disabled,false);
});

test('a failed start releases pending controls and submits only the server source descriptor',async()=>{
  const p=page({onRequest:async(route)=>{if(route==='/api/recording/start')throw new Error('Encoder unavailable');}});
  await settle();await p.chooseSource();
  p.node('capture-source').children[1].textContent='misleading client title';
  await p.click('start-recording');
  assert.deepEqual(p.requests.find(item=>item.route==='/api/recording/start').body.source,
    {kind:'window',id:'server-window',name:'Delta',width:1920,height:1080});
  assert.equal(p.node('start-recording').disabled,false);
  assert.equal(p.node('capture-source').disabled,false);
  assert.equal(p.node('generate').disabled,false);
  assert.equal(p.node('stop-recording').disabled,true);
});

test('stopping keeps import/export locked until server finalization and then opens the saved project',async()=>{
  const status={state:'recording',busy:true,session_id:'project-a'};
  const p=page({status,onRequest:async(route)=>{if(route==='/api/recording/stop'){Object.assign(status,{state:'stopping',busy:true});return status;}}});
  await settle();await p.click('stop-recording');
  assert.equal(p.node('stop-recording').disabled,true);
  assert.equal(p.node('mark-recording').disabled,true);
  assert.equal(p.node('generate').disabled,true);
  Object.assign(status,{state:'ready',busy:false});await p.tick();
  assert.equal(p.node('recording-project').hidden,false);
  assert.equal(p.node('project-source').textContent,'C:/recordings/project-a/source.mkv');
  assert.equal(p.node('export-collection').disabled,false);
  assert.equal(p.node('generate').disabled,false);
});

test('marking sends no browser timestamp and displays the fresh server count',async()=>{
  const status={state:'recording',busy:true,session_id:'project-a',marker_count:2};
  const p=page({status,onRequest:async(route)=>{if(route==='/api/recording/mark'){status.marker_count=9;return {time:123.456};}}});
  await settle();p.node('recording-clock').textContent='99:59.9';await p.click('mark-recording');
  assert.deepEqual(p.requests.find(item=>item.route==='/api/recording/mark').body,{});
  assert.equal(Number(p.node('recording-marker-count').textContent),9);
});

test('recovering an interrupted session reloads its verified server asset before allowing export',async()=>{
  const sessions=[project('project-a',{state:'interrupted'})];
  const p=page({sessions,onRequest:async(route)=>{
    if(route==='/api/recording/recover')return {id:'recovery-job'};
    if(route==='/api/job?id=recovery-job'){
      sessions[0]={...sessions[0],state:'ready',revision:5,
        source:{...sessions[0].source,path:'C:/recordings/project-a/recovered.mkv'}};
      return {id:'recovery-job',state:'complete',progress:100,result:sessions[0]};
    }
  }});await settle();await p.open();
  assert.equal(p.node('recover-recording').hidden,false);
  assert.equal(p.node('export-collection').disabled,true);
  await p.click('recover-recording');
  assert.deepEqual(p.requests.find(item=>item.route==='/api/recording/recover').body,{session_id:'project-a'});
  assert.equal(p.node('project-source').textContent,'C:/recordings/project-a/recovered.mkv');
  assert.equal(p.node('recover-recording').hidden,true);
  assert.equal(p.node('export-collection').disabled,false);
  assert.equal(p.node('project-markers').children[0].children[0].children[0].checked,true);
});

test('a rejected stop keeps capture busy and permits retry without enabling montage',async()=>{
  const status={state:'recording',busy:true,session_id:'project-a'};
  const p=page({status,onRequest:async(route)=>{if(route==='/api/recording/stop')throw new Error('Temporary connection failure');}});
  await settle();await p.click('stop-recording');
  assert.equal(p.node('stop-recording').disabled,false);
  assert.equal(p.node('start-recording').disabled,true);
  assert.equal(p.node('generate').disabled,true);
  assert.equal(vm.runInContext('recordingBusy',p.context),true);
});

for(const finalState of ['failed','cancelled']){
  test(`a ${finalState} project job releases preview and export controls`,async()=>{
    const p=page({onRequest:async(route)=>{
      if(route==='/api/recording/preview')return {id:'preview-job'};
      if(route==='/api/job?id=preview-job')return {id:'preview-job',state:finalState,stage:finalState,progress:100,error:'preview failed'};
    }});await settle();await p.open();
    await p.click(p.node('project-markers').children[0].children[1]);
    assert.equal(p.node('export-collection').disabled,false);
    assert.equal(p.node('prepare-montage').disabled,false);
    assert.equal(p.node('project-markers').children[0].children[1].disabled,false);
    assert.equal(p.node('project-preview').hidden,true);
    assert.equal(p.node('generate').disabled,false);
  });
}

test('a late preview cannot display media belonging to the previously selected project',async()=>{
  const waiting=deferred();
  const p=page({sessions:[project(),project('project-b')],onRequest:async(route)=>{
    if(route==='/api/recording/preview')return {id:'old-preview'};
    if(route==='/api/job?id=old-preview')return waiting.promise;
  }});await settle();await p.open();
  await p.click(p.node('project-markers').children[0].children[1]);
  await p.open(1);
  waiting.resolve({id:'old-preview',state:'complete',progress:100,result:{media_id:'old-media',start:7,end:15}});
  await settle();
  assert.equal(p.node('project-source').textContent,'C:/recordings/project-b/source.mkv');
  assert.equal(p.node('project-preview').hidden,true);
  assert.ok(!String(p.node('project-preview').src).includes('old-media'));
  assert.equal(p.node('export-collection').disabled,false);
});

test('an unmarked full recording can be reviewed, and a missed event saves the original frame time',async()=>{
  const session=project('project-a',{markers:[],selection:[]});
  let slice;
  const p=page({sessions:[session],onRequest:(route,body)=>{
    if(route==='/api/recording/preview'){slice=body;return {id:'review'};}
    if(route==='/api/job?id=review')return {id:'review',state:'complete',result:{...slice,media_id:'review-slice'}};
    if(route==='/api/recording/add-marker'){
      const marker={...body,source:'manual',state:'confirmed',event_types:[body.event_type],event_id:'user-miss',end:body.time};
      session.markers.push(marker);session.selection.push(marker.event_id);
      return marker;
    }
  }});
  await settle();await p.open();
  const slider=p.node('review-position');
  slider.value='21.125';await slider.handlers.input();
  await p.click('review-from-time');
  assert.deepEqual(slice,{session_id:'project-a',start:21.125,end:51.125});
  const video=p.node('project-preview'), type=p.node('missed-event-type');
  type.value='headshot';await type.handlers.change();
  assert.equal(p.node('mark-missed-frame').disabled,true);
  video.currentTime=3.375;video.readyState=2;await video.handlers.loadeddata();
  video.seeking=true;await video.handlers.seeking();assert.equal(p.node('mark-missed-frame').disabled,true);
  video.seeking=false;await video.handlers.seeked();await p.click('mark-missed-frame');
  assert.deepEqual(p.requests.find(item=>item.route==='/api/recording/add-marker').body,
    {session_id:'project-a',time:24.5,feedback:'missed',event_type:'headshot'});
  assert.equal(video.hidden,false);
  assert.match(p.node('missed-feedback-status').textContent,/00:24\.5.*爆头击杀/);
  assert.match(p.node('missed-feedback-status').textContent,/多次清晰出现的新击败奖励词/);
  assert.match(p.node('project-markers').children[0].children[0].children[1].textContent,/人工补标/);
  await p.click('review-next');
  assert.deepEqual(slice,{session_id:'project-a',start:51.125,end:80});
  assert.equal(p.node('review-next').disabled,true);
  await p.click('review-prev');
  assert.deepEqual(slice,{session_id:'project-a',start:21.125,end:51.125});
});

test('typed manual markers retain their original meaning and invalid source times are rejected',async()=>{
  const p=page({onRequest:route=>{if(route==='/api/recording/add-marker')return {source:'manual'};}});
  await settle();await p.open();
  p.node('project-marker-time').value='80';await p.click('review-from-time');
  assert.ok(!p.requests.some(item=>item.route==='/api/recording/preview'));
  p.node('project-marker-time').value='41.5';await p.click('add-project-marker');
  assert.deepEqual(p.requests.find(item=>item.route==='/api/recording/add-marker').body,{session_id:'project-a',time:41.5});
});

test('rescanning keeps the default selection automatic and persists actual review edits',async()=>{
  for(const edited of [false,true]) {
    const p=page({onRequest:route=>{
      if(route==='/api/recording/rescan')return {id:'rescan'};
      if(route==='/api/job?id=rescan')return {id:'rescan',state:'running'};
    }});
    await settle();await p.open();
    if(edited) {
      const box=p.node('project-markers').children[0].children[0].children[0];
      box.checked=false;await box.handlers.change();
    }
    await p.click('rescan-recording');
    const edits=p.requests.filter(item=>item.route==='/api/recording/selection');
    assert.equal(edits.length,edited?1:0);
    if(edited)assert.deepEqual(edits[0].body.selected_ids,[]);
    assert.ok(p.requests.some(item=>item.route==='/api/recording/rescan'));
  }
});

test('last rescan reports its matches against typed user samples independently of the number of markers',async()=>{
  const feedback={samples:3,matched:1,missed:2,by_type:{kill:{samples:2,matched:1,missed:1},knockdown:{samples:1,matched:0,missed:1}}};
  const p=page({sessions:[project('project-a',{rescan_summary:{feedback,learned_terms:['穿透击败','特殊击败']}}),project('project-b')]});
  await settle();await p.open();
  assert.match(p.node('project-summary').textContent,/3 个人工样本，识别命中 1 个，仍漏 2 个/);
  assert.match(p.node('project-summary').textContent,/普通击杀 1\/2，击倒 0\/1/);
  assert.match(p.node('project-summary').textContent,/穿透击败、特殊击败/);
  await p.open(1);
  assert.doesNotMatch(p.node('project-summary').textContent,/人工样本|穿透击败/);
});

test('withdrawal targets only a reviewed manual miss and preserves unrelated selection edits',async()=>{
  const base=project(), automatic=base.markers[0];
  const manual={...automatic,source:'manual',event_id:'plain-manual'};
  const reviewed={...manual,feedback:'missed',event_id:'reviewed-miss'};
  const session={...base,markers:[automatic,manual,reviewed],selection:[automatic.event_id,manual.event_id,reviewed.event_id]};
  const p=page({sessions:[session],onRequest:(route,body)=>{
    if(route==='/api/recording/remove-feedback'){
      session.markers=session.markers.filter(m=>m.event_id!==body.marker_id);
      session.selection=session.selection.filter(id=>id!==body.marker_id);
      return session;
    }
  }});
  await settle();await p.open();
  const rows=p.node('project-markers').children;
  assert.equal(rows[0].children.length,2);
  assert.equal(rows[1].children.length,2);
  const box=rows[0].children[0].children[0];box.checked=false;await box.handlers.change();
  const withdraw=rows[2].children[2];
  assert.equal(withdraw.textContent,'撤回漏标样本');
  await p.click(withdraw);
  assert.deepEqual(p.requests.find(x=>x.route==='/api/recording/remove-feedback').body,
    {session_id:'project-a',marker_id:'reviewed-miss'});
  assert.deepEqual(session.selection,['plain-manual']);
  assert.equal(p.node('project-markers').children.length,2);
});

test('a late project load cannot replace the latest selected project or its event IDs',async()=>{
  const waiting=deferred();
  const p=page({sessions:[project(),project('project-b')],onRequest:async(route)=>{
    if(route==='/api/recording/project?id=project-a')return waiting.promise;
  }});await settle();
  const old=p.open(0);await settle();await p.open(1);
  waiting.resolve(project());await old;
  assert.equal(p.node('project-source').textContent,'C:/recordings/project-b/source.mkv');
  await p.click('save-project-selection');
  assert.deepEqual(p.requests.find(item=>item.route==='/api/recording/selection').body.selected_ids,['project-b-marker']);
});

test('a late selection save cannot switch back to the old project or prepare its montage',async()=>{
  const waiting=deferred();
  const p=page({sessions:[project(),project('project-b')],onRequest:async(route)=>{
    if(route==='/api/recording/selection')return waiting.promise;
  }});await settle();await p.open();
  const preparing=p.click('prepare-montage');await settle();
  await p.open(1);
  waiting.resolve(project('project-a',{revision:5}));await preparing;
  assert.equal(p.node('project-source').textContent,'C:/recordings/project-b/source.mkv');
  assert.equal(vm.runInContext('recordingMontage',p.context),null);
  assert.ok(!p.requests.some(item=>item.route==='/api/probe'));
});

test('a recording stopped before the first status poll still opens the finalized project',async()=>{
  const status={state:'idle',busy:false};
  const p=page({status,onRequest:async(route)=>{
    if(route==='/api/recording/start'){Object.assign(status,{state:'recording',busy:true,session_id:'project-a'});return {session_id:'project-a'};}
    if(route==='/api/recording/stop'){Object.assign(status,{state:'stopping',busy:true});return status;}
  }});await settle();await p.chooseSource();
  await p.click('start-recording');await p.click('stop-recording');
  Object.assign(status,{state:'ready',busy:false});await p.tick();
  assert.equal(p.node('recording-project').hidden,false);
  assert.equal(p.node('project-source').textContent,'C:/recordings/project-a/source.mkv');
  assert.equal(p.node('export-collection').disabled,false);
});

test('recording busy disables montage preparation and generation across both workspaces',async()=>{
  const status={state:'idle',busy:false};
  const p=page({status});await settle();await p.open();
  Object.assign(status,{state:'recording',busy:true,session_id:'active-recording'});await p.tick();
  assert.equal(p.node('prepare-montage').disabled,true);
  assert.equal(p.node('generate').disabled,true);
  await p.click('prepare-montage');await p.click('show-import');await p.click('generate');
  assert.equal(p.requests.filter(item=>['/api/generate','/api/recording/generate','/api/recording/selection'].includes(item.route)).length,0);
  assert.equal(vm.runInContext('recordingMontage',p.context),null);
});

test('montage loads the server original and submits the project ID without client event lists',async()=>{
  const p=page({onRequest:async(route)=>{
    if(route==='/api/recording/generate')return {id:'montage-job'};
    if(route==='/api/job?id=montage-job')return new Promise(()=>{});
  }});await settle();await p.open();
  p.node('project-source').textContent='C:/wrong-client-path.mp4';
  await p.click('prepare-montage');
  assert.equal(p.node('video').value,'C:/recordings/project-a/source.mkv');
  assert.equal(p.requests.find(item=>item.route==='/api/probe').body.path,'C:/recordings/project-a/source.mkv');
  await p.click('generate');
  const sent=p.requests.find(item=>item.route==='/api/recording/generate').body;
  assert.equal(sent.session_id,'project-a');assert.equal(sent.mode,'montage');
  assert.equal(sent.options.effect_preset,'fast_finish');
  assert.equal(sent.options.motion_blur,'off');
  assert.equal(sent.events,undefined);assert.equal(sent.markers,undefined);assert.equal(sent.selected_ids,undefined);
  assert.ok(!p.requests.some(item=>item.route==='/api/test-profile'));
});

test('changing the imported path clears the recording montage binding before generation',async()=>{
  const p=page({onRequest:async(route)=>{
    if(route==='/api/generate')return {id:'import-job'};
    if(route==='/api/job?id=import-job')return new Promise(()=>{});
  }});await settle();await p.open();await p.click('prepare-montage');
  p.node('video').value='C:/other-source.mp4';await p.node('video').handlers.input();
  assert.equal(vm.runInContext('recordingMontage',p.context),null);
  await p.click('generate');
  const imported=p.requests.find(item=>item.route==='/api/generate').body;
  assert.equal(imported.video,'C:/other-source.mp4');
  assert.equal(imported.effect_preset,'fast_finish');
  assert.ok(!p.requests.some(item=>item.route==='/api/recording/generate'));
});

test('an exact import match offers saved markers and preserves edits and the previous project selection',async()=>{
  const original=project('original'), other=project('other');
  const meta={...original.source.metadata,recording_project:{id:original.id,marker_count:34}};
  const p=page({sessions:[original,other],onRequest:(route,body)=>{
    if(route==='/api/probe' && body.path===original.source.path)return meta;
    if(route==='/api/recording/generate')return {id:'cut'};
    if(route==='/api/job?id=cut')return new Promise(()=>{});
  }});
  await settle();await p.open(1);p.node('project-pre').value='7';await p.click('show-import');
  const raw=p.node('video');raw.value=original.source.path;await raw.handlers.change();
  const button=p.node('use-recording-markers');
  assert.equal(button.hidden,false);assert.match(button.textContent,/34 处录制标记/);
  assert.equal(vm.runInContext('recordingMontage',p.context),null);
  p.node('target').value='22';p.node('music').value='D:/my-music.wav';
  await p.click(button);
  assert.equal(button.hidden,true);
  assert.equal(p.node('profile-test-panel').hidden,true);
  assert.equal(p.requests.find(r=>r.route==='/api/recording/selection').body.pre,7);
  await p.click('generate');
  const request=p.requests.find(r=>r.route==='/api/recording/generate');
  assert.equal(request.body.session_id,original.id);
  assert.equal(request.body.options.target,'22');assert.equal(request.body.options.music,'D:/my-music.wav');
  assert.ok(!p.requests.some(r=>r.route==='/api/test-profile'));
});

test('stale or failed probes clear the marker shortcut and pending scans lock it',async()=>{
  const existing=project(), match={...existing.source.metadata,recording_project:{id:existing.id,marker_count:1}};
  const late=deferred(), scan=deferred();
  let count=0;
  const p=page({onRequest:(route,body)=>{
    if(route==='/api/probe' && body.path===existing.source.path){
      count++;
      if(count===1)return late.promise;
      if(count===3)throw new Error('file moved');
      return match;
    }
    if(route==='/api/test-profile')return scan.promise;
    if(route==='/api/job?id=scan')return new Promise(()=>{});
  }});
  await settle();const raw=p.node('video'), button=p.node('use-recording-markers');
  raw.value=existing.source.path;const earlier=raw.handlers.change();await settle();
  raw.value='C:/different.mp4';await raw.handlers.input();await raw.handlers.change();
  late.resolve(match);await earlier;assert.equal(button.hidden,true);
  raw.value=existing.source.path;await raw.handlers.change();assert.equal(button.hidden,false);
  await raw.handlers.change();assert.equal(button.hidden,true);
  await raw.handlers.change();const start=p.node('test-profile').handlers.click();await settle();
  assert.equal(button.disabled,true);await p.click(button);
  assert.equal(vm.runInContext('recordingMontage',p.context),null);
  scan.resolve({id:'scan'});await start;assert.equal(button.disabled,true);
});

test('the continuous slow-motion preset reaches both recorded and imported montage exports',async()=>{
  for (const recording of [true,false]) {
    const p=page({onRequest:async route=>{
      if(['/api/generate','/api/recording/generate'].includes(route))return {id:'story-job'};
      if(route==='/api/job?id=story-job')return new Promise(()=>{});
    }});
    await settle();
    if(recording){await p.open();await p.click('prepare-montage');}
    else{p.node('video').value='C:/original.mp4';}
    const preset=p.node('effect-preset');
    preset.value='fight_story';await preset.handlers.change();
    assert.equal(p.node('strength').disabled,true);
    await p.click('generate');
    const body=p.requests.find(item=>item.route===(recording?'/api/recording/generate':'/api/generate')).body;
    assert.equal((recording?body.options:body).effect_preset,'fight_story');
    preset.value='light';await preset.handlers.change();
    assert.equal(p.node('strength').disabled,recording);
  }
});

test('starting captures the current montage preset and sends false when automatic export is switched off',async()=>{
  const settings=[];
  for(const enabled of [true,false]){
    const status={state:'idle',busy:false};
    const p=page({status,onRequest:route=>{
      if(route==='/api/recording/start'){
        Object.assign(status,{state:'recording',busy:true,session_id:'capture'});
        return {session_id:'capture'};
      }
    }});
    await settle();await p.chooseSource();
    const toggle=p.node('capture-auto-montage');
    assert.equal(toggle.checked,true);
    p.node('capture-music').value='D:/音乐/战斗.wav';
    p.node('capture-color-filter').value='contrast';
    p.node('capture-effect-preset').value='impact';
    p.node('capture-motion-blur').value='medium';await p.node('capture-motion-blur').handlers.change();
    p.node('capture-target').value='28';
    if(!enabled){toggle.checked=false;await toggle.handlers.change();}
    assert.equal(p.node('capture-motion-blur').disabled,!enabled);
    await p.click('start-recording');
    settings.push(p.requests.find(item=>item.route==='/api/recording/start').body.auto_montage);
  }
  assert.deepEqual(settings,[{music:'D:/音乐/战斗.wav',color_filter:'contrast',effect_preset:'impact',motion_blur:'medium',target:28},false]);
});

test('motion blur shares one saved level across capture, imported footage and older project recuts',async()=>{
  const preferences={encoder:'cpu'};
  const sessions=[project('old',{options:{auto_montage:{motion_blur:'light'}}})];
  const options={preferences,sessions,onRequest:route=>{
    if(['/api/recording/generate','/api/generate'].includes(route))return {id:'export'};
    if(route==='/api/job?id=export')return new Promise(()=>{});
  }};
  const initial=page(options);await settle();
  for(const id of ['capture-motion-blur','motion-blur']){
    const select=markup.match(new RegExp('<select id="'+id+'"[^>]*>([\\s\\S]*?)</select>'));
    assert.deepEqual([...select[1].matchAll(/value="([^"]+)"/g)].map(match=>match[1]),['off','light','medium','strong']);
    assert.equal(initial.node(id).value,'off');
  }
  initial.node('capture-motion-blur').value='strong';
  await initial.node('capture-motion-blur').handlers.change();
  assert.equal(initial.node('motion-blur').value,'strong');
  assert.deepEqual(preferences,{encoder:'cpu','motion-blur':'strong'});
  for(const recording of [true,false]){
    const p=page(options);await settle();
    if(recording){await p.open();await p.click('prepare-montage');}
    else p.node('video').value='C:/other.mp4';
    const edit=p.node('motion-blur');
    assert.equal(edit.value,preferences['motion-blur']);
    edit.value=recording?'medium':'light';await edit.handlers.change();
    assert.equal(p.node('capture-motion-blur').value,edit.value);
    await p.click('generate');
    const route=recording?'/api/recording/generate':'/api/generate';
    const body=p.requests.find(item=>item.route===route).body;
    assert.equal((recording?body.options:body).motion_blur,edit.value);
    assert.equal(preferences['motion-blur'],edit.value);
  }
});

test('a refresh during processing displays server progress and opens the finished film when ready',async()=>{
  const status={state:'processing',busy:true,session_id:'project-a',
    auto_montage:{state:'running',stage:'渲染镜头',progress:72,detail:'1 / 2'}};
  const sessions=[project()];
  const p=page({status,sessions});await settle();
  assert.match(p.node('auto-montage-stage').textContent,/渲染镜头/);
  assert.equal(Number(p.node('auto-montage-progress').value),72);
  assert.equal(p.node('stop-recording').disabled,true);
  assert.equal(p.node('generate').disabled,true);
  const output='D:/outputs/fight.mp4';
  const result={state:'complete',output,duration:20.9,clip_count:2,media_id:'server-film'};
  sessions[0].auto_montage=result;
  Object.assign(status,{state:'ready',busy:false,auto_montage:result});await p.tick();
  assert.equal(p.node('auto-montage-result').hidden,false);
  assert.ok(p.node('auto-montage-video').src.includes('server-film'));
  assert.ok(p.node('auto-montage-output').textContent.includes(output));
  assert.equal(p.node('generate').disabled,false);
  assert.ok(!p.requests.some(item=>['/api/recording/start','/api/recording/generate'].includes(item.route)));
});

test('a fresh app restores saved media and capture options while the new editing default wins over history',async()=>{
  const preset={music:'D:/songs/saved.wav',color_filter:'contrast',effect_preset:'impact',target:38};
  const complete={state:'complete',output:'D:/outputs/saved.mp4',duration:15,clip_count:1};
  const saved=project('saved',{options:{auto_montage:preset},auto_montage:complete});
  const p=page({sessions:[saved],onRequest:route=>{
    if(route==='/api/recording/project?id=saved')return {...saved,auto_montage:{...complete,media_id:'fresh-media'}};
  }});
  await settle();
  assert.equal(p.node('auto-montage-result').hidden,false);
  assert.ok(p.node('auto-montage-video').src.includes('fresh-media'));
  assert.ok(p.node('auto-montage-output').textContent.includes(complete.output));
  assert.equal(p.node('capture-music').value,preset.music);
  assert.equal(p.node('capture-color-filter').value,preset.color_filter);
  assert.equal(p.node('capture-effect-preset').value,'fast_finish');
  assert.equal(Number(p.node('capture-target').value),preset.target);
  assert.ok(!p.requests.some(item=>item.route==='/api/recording/start'));
});

test('saving the editing default survives reload and applies to capture, import and a previous project',async()=>{
  const preferences={encoder:'cpu'}, sessions=[project('saved',{options:{auto_montage:{effect_preset:'light'}}})];
  const p=page({sessions,preferences});await settle();
  assert.equal(p.node('capture-effect-preset').value,'fast_finish');
  assert.equal(p.node('effect-preset').value,'fast_finish');
  const edit=p.node('effect-preset'), capture=p.node('capture-effect-preset');
  edit.value='fight_story';await edit.handlers.change();
  assert.equal(preferences['default-effect-preset'],undefined);
  capture.value='impact';await capture.handlers.change();await p.click('save-capture-default');
  assert.deepEqual(preferences,{encoder:'cpu','default-effect-preset':'impact'});
  assert.equal(edit.value,'fight_story');
  const again=page({sessions,preferences});await settle();
  assert.equal(again.node('capture-effect-preset').value,'impact');
  assert.equal(again.node('effect-preset').value,'impact');
  await again.open();await again.click('prepare-montage');
  assert.equal(again.node('effect-preset').value,'impact');
  assert.equal(again.node('strength').disabled,true);
  again.node('effect-preset').value='fast_finish';await again.node('effect-preset').handlers.change();
  await again.click('save-edit-default');
  assert.equal(preferences['default-effect-preset'],'fast_finish');
  assert.equal(again.node('capture-effect-preset').value,'fast_finish');
  assert.equal(again.node('save-edit-default').textContent,'当前默认方案');
});

for(const [state,message] of [['empty','这场没有可用的高光'],['failed','自动成片失败，原片已保存']]){
  test(`a saved ${state} result shows its reason and offers editing without playing a previous film`,async()=>{
    const good=project('good',{auto_montage:{state:'complete',output:'D:/good.mp4',media_id:'good-media',duration:9,clip_count:1}});
    const problem=project('problem',{auto_montage:{state,message}});
    const p=page({sessions:[good,problem]});await settle();await p.open(0);
    assert.ok(p.node('auto-montage-video').src.includes('good-media'));
    await p.open(1);
    assert.equal(p.node('auto-montage-result').hidden,false);
    assert.ok(p.node('auto-montage-summary').textContent.includes(message));
    assert.equal(p.node('auto-montage-video').hidden,true);
    assert.equal(p.node('prepare-montage').disabled,false);
    assert.equal(p.node('project-source').textContent,problem.source.path);
  });
}
