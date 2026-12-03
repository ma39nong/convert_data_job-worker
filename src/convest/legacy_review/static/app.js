'use strict';
// Folder/episode navigation and synchronized playback follow the existing subtask UI.
const $ = id => document.getElementById(id);
const state = {token:'', catalog:{roots:[],episodes:[]}, root:'', id:null, doc:null,
  videos:[], times:[], baseline:'', dirty:false, busy:false, playing:false, clock:0, leave:null};
const failures = new Set(['failure','safety','timeout']);
const seconds = t => `${Number(t).toFixed(2)} 秒`;
function message(text,error=false){$('message').textContent=text;$('message').classList.toggle('error',error);}
function button(text,fn,cls=''){const b=document.createElement('button');b.type='button';b.textContent=text;b.className=cls;b.addEventListener('click',()=>run(fn));return b;}
async function api(path,body){const r=await fetch(path,body===undefined?{}:{method:'POST',headers:{'Content-Type':'application/json','X-Review-Token':state.token},body:JSON.stringify(body)});const d=await r.json();if(!r.ok)throw Error(d.error||'请求失败');return d;}
async function run(fn){if(state.busy)return;try{await fn();}catch(e){message(e.message,true);if($('folderDialog').open){$('folderMessage').textContent=e.message;$('folderMessage').className='error';}}}
function pause(){state.playing=false;for(const v of state.videos)v.pause();$('play').textContent='播放';}
function visibleEpisodes(){const term=$('search').value.trim().toLowerCase();return state.catalog.episodes.filter(e=>(!state.root||e.root===state.root)&&(!$('gradeFilter').value||e.grade===$('gradeFilter').value)&&(!$('reviewFilter').value||e.annotated===($('reviewFilter').value==='saved'))&&(!term||`${e.name} ${e.relative} ${e.path}`.toLowerCase().includes(term)));}
function renderLibrary(){
  $('directories').replaceChildren(button(`全部目录 · ${state.catalog.episodes.length} 条`,()=>{state.root='';renderLibrary();},'directory'+(!state.root?' active':'')));
  for(const root of state.catalog.roots){const count=state.catalog.episodes.filter(e=>e.root===root).length;
    const b=button('',()=>{state.root=root;renderLibrary();},'directory'+(state.root===root?' active':''));
    const strong=document.createElement('strong');strong.textContent=root.split('/').filter(Boolean).at(-1)||root;
    const small=document.createElement('small');small.textContent=`${count} 条 · ${root}`;b.title=root;b.append(strong,small);$('directories').append(b);
  }
  renderEpisodes();
}
function renderEpisodes(){
  const rows=visibleEpisodes();$('count').textContent=rows.length;$('episodes').replaceChildren();
  for(const e of rows){const b=button('',()=>load(e.id),'episode'+(state.id===e.id?' active':''));
    const strong=document.createElement('strong');strong.textContent=`${e.name} · ${e.grade||'未评级'}`;
    const path=document.createElement('small');path.textContent=e.relative;
    const status=document.createElement('small');status.textContent=e.error?'元数据读取异常':e.annotated?'已补全':'待补全';b.append(strong,path,status);b.title=e.path;$('episodes').append(b);
  }
  if(!rows.length){const p=document.createElement('p');p.className='muted';p.textContent='没有匹配的样本';$('episodes').append(p);}
  updateButtons();
}
function review(){return {outcome:$('outcome').value,failure_code:failures.has($('outcome').value)?($('failure').value||null):null,
  segments:[...$('segments').querySelectorAll('select')].map(s=>({intervention_id:Number(s.dataset.id),failure_code:s.value}))};}
function valid(){if(!state.doc||state.doc.errors.length)return false;const r=review();return Boolean(r.outcome)&&(!failures.has(r.outcome)||Boolean(r.failure_code))&&r.segments.every(s=>s.failure_code);}
function updateButtons(){const rows=visibleEpisodes(),i=rows.findIndex(e=>e.id===state.id);$('previous').disabled=state.busy||i<=0;$('next').disabled=state.busy||i<0||i>=rows.length-1;
  $('openFolder').disabled=state.busy;$('annotationFields').disabled=state.busy;$('reload').disabled=state.busy;
  $('save').disabled=state.busy||!valid()||(!state.dirty&&state.doc?.annotated);
}
function markDirty(){state.dirty=JSON.stringify(review())!==state.baseline;$('saveState').textContent=state.dirty?'有未保存的修改':state.doc?.annotated?'已保存':'待填写并保存';$('saveState').classList.toggle('dirty',state.dirty);updateButtons();}
function fillSelect(select,choices,value,placeholder){select.replaceChildren();const empty=document.createElement('option');empty.value='';empty.textContent=placeholder;select.append(empty);
  for(const row of choices){const o=document.createElement('option');o.value=row.value;o.textContent=row.label;select.append(o);}select.value=value||'';
}
function outcomeChanged(){const outcome=$('outcome').value;$('failureField').hidden=!failures.has(outcome);
  $('outcomeHint').textContent=state.doc?.grade==='D'?'D 类统一为无效采集。每次接管原因仍需逐项填写。':failures.has(outcome)?'请选择本次没有完成的主要原因。':'任务结果与结束原因将按采集器相同规则保存。';
}
function renderForm(){const d=state.doc;$('segments').replaceChildren();$('interventionCount').textContent=`共 ${d.intervals.length} 次`;
  for(const row of d.intervals){const el=document.createElement('div');el.className='segment';el.dataset.id=row.intervention_id;
    const name=document.createElement('div');name.className='segment-title';name.textContent=`接管 ${row.intervention_id}`;const sides=document.createElement('small');sides.textContent=row.sides.map(s=>s==='left'?'左侧':'右侧').join(' / ');name.append(sides);
    const time=document.createElement('div');time.className='segment-time';time.textContent=`${row.start_seconds.toFixed(2)} – ${row.end_seconds.toFixed(2)} 秒`;
    if(row.incomplete){const warning=document.createElement('small');warning.textContent=row.open_end?'未闭合 · 显示至样本结束':'记录为未完成接管';time.append(warning);}
    const select=document.createElement('select');select.required=true;select.dataset.id=row.intervention_id;select.setAttribute('aria-label',`接管 ${row.intervention_id} 原因`);fillSelect(select,d.reasons,row.failure_code,'请选择接管原因');select.addEventListener('change',markDirty);
    el.append(name,time,select,button('跳到该段',()=>seek(row.start_seconds)));$('segments').append(el);
  }
  if(!d.intervals.length){const p=document.createElement('p');p.className='muted';p.textContent=d.errors.length?'原始接管事件异常，无法生成可靠的接管列表。':'原始事件中没有人工接管，无需填写逐次原因。';$('segments').append(p);}
  fillSelect($('outcome'),d.grade==='D'?d.outcomes.filter(o=>o.value==='invalid'):d.outcomes,d.outcome,'请选择任务结果');
  fillSelect($('failure'),d.reasons,d.failure_code,'请选择整段失败原因');outcomeChanged();
  $('diagnostics').hidden=!d.errors.length;$('diagnostics').textContent=d.errors.join('；');
  state.baseline=JSON.stringify(review());state.dirty=false;markDirty();
}
async function canLeave(){if(!state.dirty)return true;pause();$('leaveDialog').showModal();return new Promise(resolve=>{state.leave=resolve;});}
function resolveLeave(value){$('leaveDialog').close();const resolve=state.leave;state.leave=null;resolve?.(value);}
async function save(){if(state.busy||!valid())return false;pause();state.busy=true;updateButtons();try{
  const d=await api('/api/save',{id:state.id,version:state.doc.version,review:review()});state.doc=d;
  const entry=state.catalog.episodes.find(e=>e.id===state.id);if(entry)entry.annotated=true;renderForm();renderEpisodes();message('已保存到原样本，评价及校验文件已同步更新。');return true;
}catch(e){message(e.message,true);return false;}finally{state.busy=false;updateButtons();}}
async function load(id,skipLeave=false){if(state.busy||(!skipLeave&&!await canLeave()))return;
  pause();state.busy=true;state.id=id;state.doc=null;state.videos=[];state.times=[];state.clock=0;state.dirty=false;
  $('review').hidden=true;$('empty').hidden=true;$('loading').hidden=false;$('progress').removeAttribute('value');
  $('videos').replaceChildren();$('progressText').textContent='正在读取并校验原始 MCAP…';$('saveState').textContent='正在加载';
  const entry=state.catalog.episodes.find(e=>e.id===id);$('title').textContent=entry?.name||'正在加载';$('subtitle').textContent=entry?.path||'';$('grade').hidden=true;renderEpisodes();
  try{const {job}=await api('/api/load',{id});let result;
    for(;;){const j=await api(`/api/job?job=${encodeURIComponent(job)}`);if(j.state==='failed')throw Error(j.error);if(j.state==='completed'){result=j.result;break;}
      const p=j.progress;if(p){$('progress').value=p.fraction||0;$('progressText').textContent=p.stage==='remux'?`正在验证${p.camera}视频…`:`正在读取原始 MCAP… ${Math.round((p.fraction||0)*100)}%`;}
      await new Promise(r=>setTimeout(r,350));
    }
    state.doc=result;state.times=await api(`/api/times?id=${encodeURIComponent(id)}&camera=cam0`);
    for(const [key,meta]of Object.entries(result.videos)){const card=document.createElement('div');card.className='video-card';const video=document.createElement('video');video.muted=true;video.playsInline=true;video.preload='auto';video.src=`/api/video?id=${encodeURIComponent(id)}&camera=${encodeURIComponent(key)}&v=${encodeURIComponent(result.media_key)}`;video.setAttribute('aria-label',`${meta.label}视频`);
      video.addEventListener('error',()=>{pause();message(`${meta.label}视频播放失败，请检查浏览器 H264 支持或重新加载。`,true);});
      video.addEventListener('loadedmetadata',()=>{video.playbackRate=Number($('speed').value);drawTimeline();});
      const label=document.createElement('div');label.className='video-label';const text=document.createElement('span');text.textContent=meta.label;const count=document.createElement('span');count.textContent=`${meta.frames} 帧`;label.append(text,count);card.append(video,label);$('videos').append(card);state.videos.push(video);
    }
    state.videos[0].addEventListener('ended',()=>pause());$('grade').hidden=false;$('grade').textContent=`${result.grade||'—'} · ${result.grade_label}`;
    $('seek').max=result.duration;$('seek').value=0;$('review').hidden=false;renderForm();updateTime(0);
    message(result.errors.length?'原始接管事件存在问题，可回看视频，修复事件前不能保存。':result.annotated?'已读取现有评价，可以修改后原位保存。':'已检测原始接管事件，请回看并填写原因。',Boolean(result.errors.length));
  }catch(e){state.doc=null;$('empty').hidden=false;message(e.message,true);}finally{state.busy=false;$('loading').hidden=true;updateButtons();}
}
function updateTime(t){state.clock=t;$('seek').value=t;$('time').textContent=`${t.toFixed(2)} / ${(state.doc?.duration||0).toFixed(2)} 秒`;for(const el of $('segments').querySelectorAll('.segment')){const row=state.doc?.intervals.find(r=>r.intervention_id===Number(el.dataset.id));el.classList.toggle('active',Boolean(row&&t>=row.start_seconds&&t<row.end_seconds));}drawTimeline();}
function seek(t){if(!state.doc||state.busy)return;pause();t=Math.max(0,Math.min(state.doc.duration,t));for(const v of state.videos){const end=Number.isFinite(v.duration)?v.duration:t;v.currentTime=Math.min(t,end);}updateTime(t);}
async function play(){if(!state.doc||state.busy)return;if(state.playing){pause();return;}if(state.videos[0].ended)seek(0);try{for(const v of state.videos)v.playbackRate=Number($('speed').value);await Promise.all(state.videos.map(v=>v.play()));state.playing=true;$('play').textContent='暂停';}catch(e){pause();message('无法播放视频：'+e.message,true);}}
function step(direction){if(!state.times.length)return;const now=state.clock;let i=state.times.findIndex(t=>t>now+.0005);if(i<0)i=state.times.length;const index=direction>0?Math.min(i,state.times.length-1):Math.max(0,i-2);seek(state.times[index]);}
function tick(){if(state.doc&&state.playing&&state.videos.length){const master=state.videos[0];if(!master.paused){for(const v of state.videos.slice(1))if(Math.abs(v.currentTime-master.currentTime)>.1)v.currentTime=Math.min(master.currentTime,Number.isFinite(v.duration)?v.duration:master.currentTime);updateTime(master.currentTime);}}requestAnimationFrame(tick);}
function drawTimeline(){if(!state.doc)return;const canvas=$('timeline'),width=canvas.clientWidth;if(!width)return;const ratio=window.devicePixelRatio||1;canvas.width=Math.round(width*ratio);canvas.height=64*ratio;const c=canvas.getContext('2d');c.scale(ratio,ratio);c.clearRect(0,0,width,64);const dur=state.doc.duration||1;
  c.fillStyle='#edf1eb';c.fillRect(0,11,width,33);c.font='11px system-ui';
  for(const row of state.doc.intervals){const x=Math.max(0,row.start_seconds/dur*width),right=Math.min(width,row.end_seconds/dur*width),active=state.clock>=row.start_seconds&&state.clock<row.end_seconds;c.fillStyle=active?'#285c46':row.incomplete?'#e0a35c':'#b4cbb6';c.fillRect(x,11,Math.max(2,right-x),33);c.fillStyle=active?'#fff':'#284b35';if(right-x>29)c.fillText(`接管 ${row.intervention_id}`,x+5,31,Math.max(1,right-x-9));else if(right-x>10)c.fillText(String(row.intervention_id),x+3,31,Math.max(1,right-x-5));else{c.fillStyle='#285c46';c.fillText(String(row.intervention_id),Math.min(x,width-15),9);}}
  const cursor=Math.min(width-1,Math.max(1,state.clock/dur*width));c.strokeStyle='#9a4d31';c.lineWidth=2;c.beginPath();c.moveTo(cursor,4);c.lineTo(cursor,49);c.stroke();c.fillStyle='#718176';c.font='10px system-ui';c.fillText('0 秒',4,60);const label=seconds(dur);c.fillText(label,Math.max(4,width-c.measureText(label).width-4),60);
}
async function browse(path){const d=await api('/api/browse?path='+encodeURIComponent(path));$('folderPath').value=d.path;$('folderPath').dataset.parent=d.parent;$('folders').replaceChildren();$('folderMessage').textContent=`${d.folders.length} 个子文件夹`;$('folderMessage').className='';for(const f of d.folders){const row=document.createElement('div');row.className='folder-row';const text=document.createElement('span');text.textContent=f.name;row.append(text,button('打开',()=>browse(f.path)));$('folders').append(row);}}
async function openFolder(){$('folderDialog').showModal();try{await browse($('folderPath').value||state.catalog.roots[0]||state.catalog.home||'/');}catch(e){$('folderMessage').textContent=e.message;}}
async function useFolder(){if(state.busy)return;state.busy=true;updateButtons();try{state.catalog=await api('/api/folder',{path:$('folderPath').value});state.root=state.catalog.roots.at(-1)||'';renderLibrary();$('folderDialog').close();message('目录已读取，请选择一个样本。');}finally{state.busy=false;updateButtons();}}
$('annotationForm').addEventListener('submit',e=>{e.preventDefault();run(save);});
$('outcome').addEventListener('change',()=>{outcomeChanged();markDirty();});$('failure').addEventListener('change',markDirty);
$('play').addEventListener('click',()=>run(play));$('back').addEventListener('click',()=>seek(state.clock-5));$('forward').addEventListener('click',()=>seek(state.clock+5));$('seek').addEventListener('input',()=>seek(Number($('seek').value)));
$('speed').addEventListener('change',()=>{for(const v of state.videos)v.playbackRate=Number($('speed').value);});
$('timeline').addEventListener('click',e=>{if(!state.doc)return;const r=$('timeline').getBoundingClientRect(),t=(e.clientX-r.left)/r.width*state.doc.duration;const row=state.doc.intervals.find(s=>t>=s.start_seconds&&t<=s.end_seconds);seek(row?row.start_seconds:t);});
$('timeline').addEventListener('mousemove',e=>{if(!state.doc)return;const r=$('timeline').getBoundingClientRect(),t=(e.clientX-r.left)/r.width*state.doc.duration,row=state.doc.intervals.find(s=>t>=s.start_seconds&&t<=s.end_seconds);$('timeline').title=row?`接管 ${row.intervention_id} · ${row.start_seconds.toFixed(2)} – ${row.end_seconds.toFixed(2)} 秒${row.incomplete?' · 未完成':''}`:seconds(t);});
for(const [id,delta]of [['previous',-1],['next',1]])$(id).addEventListener('click',()=>run(()=>{const rows=visibleEpisodes(),index=rows.findIndex(e=>e.id===state.id);if(rows[index+delta])return load(rows[index+delta].id);}));
$('reload').addEventListener('click',()=>run(()=>load(state.id)));$('openFolder').addEventListener('click',()=>run(openFolder));$('closeFolder').addEventListener('click',()=>$('folderDialog').close());
$('browseFolder').addEventListener('click',()=>run(()=>browse($('folderPath').value)));$('folderUp').addEventListener('click',()=>run(()=>browse($('folderPath').dataset.parent||'/')));$('useFolder').addEventListener('click',()=>run(useFolder));
$('folderPath').addEventListener('keydown',e=>{if(e.key==='Enter'){e.preventDefault();run(()=>browse($('folderPath').value));}});
for(const id of ['search','gradeFilter','reviewFilter'])$(id).addEventListener(id==='search'?'input':'change',renderEpisodes);
$('leaveCancel').addEventListener('click',()=>resolveLeave(false));$('leaveDiscard').addEventListener('click',()=>resolveLeave(true));$('leaveSave').addEventListener('click',()=>run(async()=>{if(await save())resolveLeave(true);}));$('leaveDialog').addEventListener('cancel',e=>{e.preventDefault();resolveLeave(false);});
window.addEventListener('beforeunload',e=>{if(state.dirty){e.preventDefault();e.returnValue='';}});window.addEventListener('resize',drawTimeline);
document.addEventListener('keydown',e=>{if($('folderDialog').open||$('leaveDialog').open)return;
  if((e.ctrlKey||e.metaKey)&&e.key.toLowerCase()==='s'){e.preventDefault();run(save);return;}
  if(['INPUT','SELECT','TEXTAREA'].includes(e.target.tagName)||e.target.isContentEditable)return;
  if(!state.doc||state.busy)return;if(e.code==='Space'){e.preventDefault();run(play);}if(e.key==='ArrowLeft'||e.key==='ArrowRight'){e.preventDefault();const delta=e.key==='ArrowLeft'?-1:1;e.shiftKey?seek(state.clock+5*delta):step(delta);}
});
api('/api/bootstrap').then(d=>{state.token=d.token;state.catalog=d;$('connection').textContent='已连接';renderLibrary();requestAnimationFrame(tick);}).catch(e=>{message(e.message,true);$('connection').textContent='连接失败';});
