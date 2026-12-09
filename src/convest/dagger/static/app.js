'use strict';
const $=id=>document.getElementById(id);let token='',cfg=null,last=null,dirty=false,browse=null,preview=null,roiReady=false,roiChecking=false;
const names={stopped:'未开始',starting:'启动中',running:'自动处理中',stopping:'等待当前作业收尾',error:'进程异常',waiting_stable:'等待文件稳定',waiting_close:'等待录制收尾',waiting_review:'等待评价',ready:'等待验收',validating:'验收中',converting:'转换中',converted:'等待封批',needs_fix:'需要修正',excluded:'无有效训练片段',archive_only:'仅归档原包',completed:'已完成',superseded:'已由新版本替代',pending:'等待上传',uploaded:'已归档',uploading:'上传中',disabled:'未启用',retry:'等待重试',sealing:'封批中',watching:'等待新录制',raw_upload:'原包上传',dataset_upload:'成品上传',recorder_check:'录制端完整核验',native_export:'原生流转换',native_codec_audit:'视频与编码核验',native_audit:'原生成品完整核验',training_alignment:'生成normal与BC/RECAP片段'};
const text=(node,value)=>node.textContent=value??'';
function notice(message,error=false){text($('notice'),message);$('notice').className=error?'error':'success';}
async function api(path,body){const r=await fetch('/api/dagger/'+path,body===undefined?{}:{method:'POST',headers:{'Content-Type':'application/json','X-Workflow-Token':token},body:JSON.stringify(body)});const data=await r.json();if(!r.ok)throw Error(data.error||r.statusText);return data;}
function fields(obj,prefix=''){for(const [key,value] of Object.entries(obj)){const id=prefix+key;if(value&&typeof value==='object'&&!Array.isArray(value)){fields(value,id+'.');continue;}const e=$(id);if(e){if(e.type==='checkbox')e.checked=value;else e.value=value;}}}
// Keep machine identifiers stable for existing run specs and model assets.
function renderROIProfile(profile){
 const select=$('roi.profile');
 const current=document.createElement('option');
 current.value='in_hand119_right_truss_v1';text(current,'右手持串与番茄区域');
 select.replaceChildren(current);
 // Legacy mode remains readable for saved tasks, not a second everyday choice.
 if(profile==='old100_r11'){
  const legacy=document.createElement('option');legacy.value=profile;
  text(legacy,'双手交互区域（旧版兼容）');select.append(legacy);
 }
 select.value=profile;
}
function read(obj,prefix=''){const result=structuredClone(obj);for(const [key,value] of Object.entries(obj)){const id=prefix+key,e=$(id);if(value&&typeof value==='object'&&!Array.isArray(value))result[key]=read(value,id+'.');else if(e)result[key]=e.type==='checkbox'?e.checked:(e.type==='number'||e.id==='training_fps')?Number(e.value):e.value;}if(prefix===''&&result.recap_generation)result.recap_generation.output_root=result.recap_root;return result;}
const sshChecks = new Map();
async function checkServer(key, force = true) {
 const b=document.querySelector(`[data-check-server="${key}"]`);
 const output=$(key==='data_server'?'data-server-result':'training-server-result');
 const target=read(cfg)[key], identity=SSHStatus.identity(target);
 const serial=(sshChecks.get(key)||0)+1;sshChecks.set(key,serial);
 const current=()=>sshChecks.get(key)===serial&&SSHStatus.identity(read(cfg)[key])===identity;
 b.disabled=true;text(output,'正在测试 SSH、Python 和 rsync…');output.className='connection-result';
 try {
  const tested=await SSHStatus.check(target,()=>api('check',{server:target}),force);
  if(!current())return;
  if(!tested.ok)throw Error(tested.error);
  if(!tested.result.rsync)throw Error('SSH 已连接，但服务器未安装 rsync，暂不能上传');
  text(output,`连接成功 · ${target.user}@${target.host}:${target.port} · 测试于 ${SSHStatus.time(tested)}`);
  output.className='connection-result success';
 }catch(e){if(current()){text(output,'连接失败：'+e.message);output.className='connection-result error';}}
 finally{if(sshChecks.get(key)===serial)b.disabled=false;}
}
document.querySelectorAll('[data-check-server]').forEach(b=>{
 const key=b.dataset.checkServer,output=$(key==='data_server'?'data-server-result':'training-server-result');
 document.querySelectorAll(`[id^="${key}."]`).forEach(e=>e.addEventListener('input',()=>{
  sshChecks.set(key,(sshChecks.get(key)||0)+1);b.disabled=false;
  text(output,'连接设置已修改，请重新测试');output.className='connection-result';
 }));b.onclick=()=>checkServer(key);
});
const defaultPrompts={goal:'Harvest all tomatoes into the left basket and return stem to right plate',pickup:'Right hand grasps and lifts the truss to the center',harvest:'Left hand picks tomatoes into left basket while right hand holds truss',adjust:'Right hand adjusts tomato truss position and orientation at the center',return:'Right hand returns the held object to the right plate'};
const defaultReasonMap={F01_early:'harvest',F02_retry:'harvest',F03_roll:'harvest',F04_other:null};
function renderPromptPresets(preferred=$('prompt-preset').value){
 const select=$('prompt-preset'),effective=cfg.prompt_templates||defaultPrompts;
 const activeMap=cfg.reason_stage_map||defaultReasonMap;
 const equal=(value,mapping=defaultReasonMap)=>Object.keys(defaultPrompts).every(k=>value[k]===effective[k])&&JSON.stringify(Object.entries(mapping).sort())===JSON.stringify(Object.entries(activeMap).sort());
 const option=(value,label)=>{const o=document.createElement('option');o.value=value;text(o,label);return o;};
 select.replaceChildren(option('tomato','番茄采摘'));
 const preferredValues=preferred?.startsWith('saved:')?cfg.prompt_presets?.[preferred.slice(6)]:null;
 let selected=preferredValues&&equal(preferredValues,cfg.reason_presets?.[preferred.slice(6)]||defaultReasonMap)?preferred:equal(defaultPrompts)?'tomato':null;
 for(const [name,values] of Object.entries(cfg.prompt_presets||{})){
  const value='saved:'+name;select.append(option(value,name));
  if(selected===null&&equal(values,cfg.reason_presets?.[name]||defaultReasonMap))selected=value;
 }
 if(selected===null){select.append(option('custom','自定义（当前）'));selected='custom';}
 select.value=selected;
}
function applyPromptPreset(){
 const selected=$('prompt-preset').value;
 if(selected==='custom')return;
 const values=selected==='tomato'?defaultPrompts:cfg.prompt_presets[selected.slice(6)];
 cfg.prompt_templates=structuredClone(values);cfg.reason_stage_map=structuredClone(selected==='tomato'?defaultReasonMap:cfg.reason_presets?.[selected.slice(6)]||defaultReasonMap);dirty=true;renderPromptPresets();
 notice('任务预设已切换，请点击“保存设置”。沿用采集时指令模式仍使用原记录。');
}
$('open-prompt-presets').onclick=()=>{renderPromptPresets();$('prompt-picker').showModal();};
$('use-prompt-preset').onclick=()=>{applyPromptPreset();$('prompt-picker').close();};
$('cancel-prompt-picker').onclick=()=>{$('prompt-picker').close();renderPromptPresets();};
function editorPrompts(){
 const values=Object.fromEntries(Object.keys(defaultPrompts).map(k=>[k,$('prompt_mode').value==='goal'&&k!=='goal'?(cfg.prompt_templates||defaultPrompts)[k]:$('prompt-text-'+k).value.trim()]));
 if(Object.values(values).some(v=>!v)){text($('prompt-editor-error'),'请填写整任务及各阶段的指令。');return null;}
 return values;
}
$('save-prompt-preset').onclick=()=>{
 const values=editorPrompts(),mapping=editorReasonMap(),name=$('prompt-preset-name').value.trim();if(!values||!mapping)return;
 if(!name||name==='番茄采摘'){text($('prompt-editor-error'),'请给自己的预设命名；“番茄采摘”为内置预设。');return;}
 cfg.prompt_presets={...(cfg.prompt_presets||{}),[name]:structuredClone(values)};
 cfg.reason_presets={...(cfg.reason_presets||{}),[name]:structuredClone(mapping)};cfg.reason_stage_map=mapping;
 cfg.prompt_templates=values;dirty=true;renderPromptPresets('saved:'+name);$('prompt-editor').close();
 notice('预设“'+name+'”已应用，请点击“保存设置”。同名预设会更新。');
};
function renderPromptHelp(){
 const source={reason:'按接管原因配置训练目标；未映射区间使用整任务指令，阶段保留未知。',goal:'整条使用任务指令，不要求阶段标注，也不补造阶段标签。'};
 text($('prompt-summary'),source[$('prompt_mode').value]);
 text($('prompt-help'),'采集记录、接管原因和训练标注分别保留。只有需要修改目标时才编辑设置。');
}
$('prompt_mode').addEventListener('change',renderPromptHelp);
$('edit-prompts').onclick=()=>{
 const values=cfg.prompt_templates||defaultPrompts;
 for(const key of Object.keys(defaultPrompts))$('prompt-text-'+key).value=values[key];
 const selected=$('prompt-preset').value;$('prompt-preset-name').value=selected.startsWith('saved:')?selected.slice(6):'';
 renderReasonEditor();
 text($('prompt-editor-error'),'');$('prompt-editor').showModal();
};
$('cancel-prompts').onclick=()=>$('prompt-editor').close();
$('apply-prompts').onclick=()=>{
 const values=editorPrompts(),mapping=editorReasonMap();if(!values||!mapping)return;
 cfg.reason_stage_map=mapping;cfg.prompt_templates=values;dirty=true;renderPromptPresets();$('prompt-editor').close();notice('训练指令已应用，请点击“保存设置”。');
};
function addReasonRow(code='',stage='harvest'){
 const row=document.createElement('tr'),name=document.createElement('input'),select=document.createElement('select');
 name.value=code;name.placeholder='例如 F05_offset';name.readOnly=code==='F04_other';name.dataset.reasonCode='true';
 select.dataset.reasonStage='true';
 for(const [value,label] of [['','不训练'],['harvest','采摘（harvest）'],['pickup','拿起（pickup）'],['adjust','调整（adjust）'],['return','放回（return）']]){
  const option=document.createElement('option');option.value=value;text(option,label);select.append(option);
 }
 select.value=stage||'';select.disabled=code==='F04_other';
 for(const node of [name,select]){const td=document.createElement('td');td.append(node);row.append(td);}
 $('reason-stage-rows').append(row);
}
function renderReasonEditor(){
 const goal=$('prompt_mode').value==='goal';$('stage-prompt-fields').hidden=goal;
 text($('prompt-editor-help'),goal?'整条数据及BC片段只使用整任务指令；阶段可以缺失，不会补造标签。':'修改训练文本和接管原因映射。采集时的阶段与Prompt原样保留；F04只留记录，不训练。');
 $('reason-stage-rows').replaceChildren();for(const [code,stage] of Object.entries(cfg.reason_stage_map||defaultReasonMap))addReasonRow(code,stage);
}
function editorReasonMap(){
 if($('prompt_mode').value==='goal')return structuredClone(cfg.reason_stage_map||defaultReasonMap);
 const result={};
 for(const row of $('reason-stage-rows').querySelectorAll('tr')){
  const code=row.querySelector('[data-reason-code]').value.trim(),stage=row.querySelector('[data-reason-stage]').value||null;
  if(!/^F(?!00)[0-9]{2}_[A-Za-z0-9_]+$/.test(code)||Object.keys(result).some(k=>k.slice(1,3)===code.slice(1,3))){text($('prompt-editor-error'),'原因编码须与采集记录一致且编号不重复，例如 F01_early。');return null;}
  result[code]=code==='F04_other'?null:stage;
 }
 result.F04_other=null;return result;
}
$('add-reason-row').onclick=()=>addReasonRow();
function nativeMode(){return (cfg?.output_profile||'native_indexed_v2')==='native_indexed_v2';}
function renderMode(){$('roi-settings').hidden=$('image_mode').value!=='four';renderPromptHelp();const n=nativeMode(),layered=n&&$('materialize_training').checked;text($('pipeline-hint'),layered?(cfg.upload_202?'原包核验 → 原生母本到202 → 完整normal → 按原因封包BC / 完整RECAP到28':'原包核验 → 母本本地保留（202暂缓） → 完整normal / 按原因BC / 完整RECAP到28'):n?'录制端核验 → 原生转换 → 视频与编码核验 → 成品完整核验 → 封批与按设置上传':'清洗 → 30Hz转换 → BC / RECAP分批 → 按设置上传');text($('layout-hint'),layered?'先保存完整normal；BC按接管原因提取并独立封包，RECAP保留完整过程及正负信号。F04不参与训练。':n?'A/B逐条转换并核验，攒够条数后收集为批次，也可提前封批。BC/RECAP共用原生底层数据，清洗、30Hz、Prompt和ROI在加载时应用。':'BC、RECAP与A/B分开存放；转换时清洗并生成30Hz视频，不做speedup。');$('training_fps').disabled=!layered;for(const k of ['bc_root','recap_root'])$(k).closest('label').hidden=!layered;}
async function checkExportSetup(){renderMode();if(nativeMode()){$('prepare-roi').hidden=true;roiReady=true;text($('export-readiness'),$('materialize_training').checked?($('image_mode').value==='four'?'母本保存三路原生视频；normal按所选频率保存图像，四路模式实际生成ROI。':'母本与normal均使用三路RGB，不生成ROI。'):'三路原生视频完整保存；四路在训练加载时生成ROI。');$('export-readiness').className='hint success';if(last)render(last);return;}const four=$('image_mode').value==='four';$('prepare-roi').hidden=!four;if(!four){$('export-readiness').className='hint success';text($('export-readiness'),'三路已准备好：使用现有三路视频，下面的高级参数无需填写。');roiReady=true;if(last)render(last);return;}if(roiChecking)return;roiChecking=true;roiReady=false;$('start').disabled=true;$('prepare-roi').disabled=true;text($('export-readiness'),'正在检查已配置的四路资源…');try{const requested=read(cfg).roi;const result=await api('prepare-roi',{roi:requested});if(JSON.stringify(read(cfg).roi)!==JSON.stringify(requested)){roiReady=false;text($('export-readiness'),'高级配置已修改，请重新检查。');return;}roiReady=result.ready;text($('export-readiness'),result.message);$('export-readiness').className=result.ready?'hint success':'hint error';}catch(e){text($('export-readiness'),'四路配置检查失败：'+e.message);roiReady=false;}finally{roiChecking=false;$('prepare-roi').disabled=false;if(last)render(last);}}
$('image_mode').addEventListener('change',()=>{checkExportSetup();});$('prepare-roi').onclick=checkExportSetup;
document.querySelectorAll('[id^="roi."]').forEach(e=>e.addEventListener('change',()=>{roiReady=false;if(!nativeMode()&&$('image_mode').value==='four'){text($('export-readiness'),'高级配置已修改，请重新检查后保存。');$('start').disabled=true;}}));
function button(label,fn){const b=document.createElement('button');text(b,label);b.onclick=()=>Promise.resolve(fn()).catch(e=>notice(e.message,true));return b;}
function cell(row,value){const td=document.createElement('td');text(td,value);row.append(td);return td;}
function renderTrial(report){$('trial-report').hidden=!report;if(!report)return;const rows=report.results||[];text($('trial-source'),report.source);text($('trial-summary'),`${report.state==='running'?'本地测试进行中':'本地测试已结束'} · ${report.selected_count} 条 · 成功 ${report.converted_count||0} 条 · 不上传服务器`);text($('trial-output'),report.output?'本机成品目录：'+report.output:'');const native=report.native_trial;const audit=report.latest_conformance;$('trial-native-preview').hidden=!native;if(native){text($('trial-summary'),`已核验原生样包 · ${native.recorder?.episodes||5} 条录制 · ${native.lerobot?.counts?.pass||0} 项通过（兼容修复版） · 不上传服务器`);text($('trial-output'),'本机原生样包：'+(native.package||native.output));}text($('trial-conformance'),audit?`最新规范审核：${audit.raw_summary}；${audit.output_summary}`:'最新规范审核：未执行');$('trial-conformance').className=audit?.output_status==='FAILED'?'error':'hint';$('trial-items').replaceChildren(...rows.map(row=>{const tr=document.createElement('tr');cell(tr,row.episode);cell(tr,row.state==='completed'?'通过':row.state==='failed'?'失败':row.state||'等待');cell(tr,row.BC?.frames??'—');cell(tr,row.RECAP?.frames??'—');cell(tr,row.error||row.note||'');return tr;}));}
function validationSummary(v){if(!v)return '历史记录：未登记分层核验结果';const status={PASSED:'通过',FAILED:'不通过',INCOMPLETE:'证据不足',NOT_CHECKED:'未核验',NOT_APPLICABLE:'不适用',PASSED_COMPATIBILITY_VARIANT:'兼容修复版通过',NOT_CERTIFIED_DAGGER_ADMITTED:'未认证；DAgger准入通过'};if(v.output_profile==='native_indexed_v2')return `原包完整性：${status[v.source_integrity]||'未完成'}；录制器核验：${status[v.recorder_conformance]||'未核验'}；原生成品：${status[v.publication_conformance]||'待核验'}`;return `原包完整性：${status[v.source_integrity]||'未完成'}；DAgger业务：${status[v.dagger_business]||'未完成'}；录制器合规：${status[v.recorder_conformance]||'未核验'}；成品：30Hz带动作掩码（非native_indexed_v2）`;}
function visibleWarnings(item){return item.validation?.output_profile==='native_indexed_v2'?[]:(item.warnings||[]);}
function render(s){renderRecapJob(s);last=s;renderBCQueue(s.bc_queue);renderTrial(s.trial_report);text($('server-state'),'本机已连接');$('server-state').className='pill';text($('disk'),s.disk?`可用空间 ${(s.disk.free/1024**3).toFixed(1)} GiB`:'');const running=['running','starting','stopping'].includes(s.runtime.state);text($('runtime'),names[s.runtime.state]||s.runtime.state);text($('progress'),s.runtime.error||`${names[s.progress.phase]||s.progress.phase||''} ${s.progress.episode||s.progress.batch||''}`);$('save').disabled=running;$('start').disabled=running||(!nativeMode()&&$('image_mode').value==='four'&&!roiReady);$('retry').disabled=running;$('stop').disabled=!running;$('flush').disabled=s.runtime.state!=='running'||s.runtime.can_flush===false;document.querySelectorAll('main section input,main section select,main section [data-browse]').forEach(e=>e.disabled=running);syncGroupControls(running);const counts={};for(const i of s.items)counts[i.state]=(counts[i.state]||0)+1;$('counts').replaceChildren(...Object.entries(counts).map(([k,v])=>{const span=document.createElement('span');span.className='badge';text(span,`${names[k]||k} ${v}`);return span;}));$('items').replaceChildren();for(const i of s.items){const tr=document.createElement('tr');cell(tr,i.episode);cell(tr,`${i.group} / ${{success:'成功',failure:'失败',unknown:'结果未知'}[i.task_result]||'结果未标注'}`);cell(tr,names[i.state]||i.state);cell(tr,i.release?.status==='released'?'已归档 · 本机原包已释放':names[i.raw_state]||i.raw_state);const media=cell(tr,i.media?`原包 ${i.media.recorded_rgb_count} 路RGB；存储 ${i.media.output_rgb_count||'待生成'} 路${i.media.load_rgb_count?' / 加载 '+i.media.load_rgb_count+' 路':''}`:'待验收');const released=s.batches.find(b=>b.id===i.batch_id)?.release;if(released)media.append(document.createTextNode(' · 本机成品'+(released.status==='released'?'已释放':'释放中')));else for(const p of Object.keys(i.outputs||{}))media.append(button(`预览 ${p}`,()=>openPreview(i.id,p)));const detail=cell(tr,[validationSummary(i.validation),i.error,i.raw_error,i.cleanup_error,...Object.values(i.excluded||{}),...visibleWarnings(i)].filter(Boolean).join('\n')||'—');if(i.error||i.raw_error||i.cleanup_error)detail.className='error';$('items').append(tr);}$('batches').replaceChildren(...s.batches.slice(-8).reverse().map(b=>{const p=document.createElement('p');text(p,`${b.id} · ${b.members.length} 条 · ${names[b.state]||b.state}${b.release?' · '+(b.release.status==='released'?'本机成品已释放':'本机成品释放中'):''}${b.cleanup_error?' · '+b.cleanup_error:''}${b.bc_ignored_reason_rows?' · BC未收录（normal保留）：'+Object.entries(b.bc_ignored_reason_rows).map(([k,n])=>k+' '+n+'行').join('，'):''}${b.training_validation?' · '+Object.values(b.training_validation).map(v=>v.variant+': '+v.frames+'帧 / '+v.episodes+'段').join('；'):''}${b.error?' · '+b.error:''}`);if(b.error||b.cleanup_error)p.className='error';for(const [key,receipt] of Object.entries(b.training_prompts||{})){const details=document.createElement('details'),summary=document.createElement('summary');text(summary,'实际训练指令 · '+key);details.append(summary);const source=document.createElement('p');text(source,'来源：'+receipt.source);details.append(source);for(const value of receipt.tasks){const line=document.createElement('p');text(line,value);details.append(line);}p.append(details);}return p;}));}

function renderBCQueue(q){const node=$('bc-queue');if(!node)return;const counts={};for(const c of Object.values(q?.clips||{})){if(c.state==='pending')counts[c.reason]=(counts[c.reason]||0)+1;}text(node,Object.entries(counts).map(([r,n])=>r+' 待封包 '+n+'条').concat((q?.batches||[]).map(b=>b.reason+' · '+b.clips.length+'条 · '+(names[b.state]||b.state)+(b.error?' · '+b.error:''))).join('；')||'暂无待封包接管片段');}
async function action(kind){try{if(kind==='save'){const value=read(cfg);value.group_policies=readGroupPolicies();value.upload_raw=Object.values(value.group_policies).some(p=>p.upload);value.upload_202=Object.values(value.group_policies).some(p=>p.convert);if(value.output_profile==='native_indexed_v2')value.purpose_layout='reason-recap-v2';value.purposes=['BC','RECAP'].filter(p=>$(p).checked);const s=await api('save',value);cfg=s.settings;dirty=false;fields(cfg);renderRecapConfig(true);renderROIProfile(cfg.roi.profile);renderPromptPresets();renderGroupPolicies();render(s);checkExportSetup();notice('设置已保存。');}else{if(kind==='start'&&dirty)throw Error('设置有修改，请先保存');render(await api(kind,{}));notice({start:'已开始自动处理。',stop:'已请求停止，当前作业会完成收尾。',flush:'已请求提前封批；待当前转换完成后处理。',retry:'已重试待修正项和上传队列。'}[kind]);}}catch(e){notice(e.message,true);}}
for(const key of ['save','start','stop','flush','retry'])$(key).onclick=()=>action(key);
document.querySelectorAll('main input,main select').forEach(e=>e.addEventListener('change',()=>{dirty=true;}));
async function browseAt(path){const live=read(cfg);const s=await api('browse',{path,files:browse.files,server:browse.server?live[browse.server]:null});browse.current=s.path;browse.parent=s.parent;$('browse-path').value=s.path;$('browse-list').replaceChildren(...s.entries.map(e=>button((e.directory===false?'📄 ':'📁 ')+e.name,()=>{if(e.directory===false){$(browse.id).value=e.path;dirty=true;$('browser').close();}else return browseAt(e.path);})));}
document.querySelectorAll('[data-browse]').forEach(b=>b.onclick=async()=>{browse={id:b.dataset.browse,files:!!b.dataset.files,server:b.dataset.server};try{await browseAt($(browse.id).value);$('browser').showModal();}catch(e){notice('目录读取失败：'+e.message+'；也可直接填写路径。',true);}});
$('browse-go').onclick=()=>browseAt($('browse-path').value).catch(e=>notice(e.message,true));$('browse-up').onclick=()=>browseAt(browse.parent).catch(e=>notice(e.message,true));$('browse-use').onclick=()=>{$(browse.id).value=browse.current;dirty=true;$('browser').close();};$('browse-close').onclick=()=>$('browser').close();
async function openPreview(item,purpose){const p=await api(`preview?item=${encodeURIComponent(item)}&purpose=${purpose}`);preview={...p,item,purpose};text($('preview-info'),p.native?`原生样包 · ${p.source_count} 条录制 · ${p.info.total_frames} 条原生参考行 · ${p.videos.length} 个视频；以下为完整原生回放，30Hz与ROI在训练加载时生成。`:`${purpose} · ${p.info.total_frames} 帧 · ${p.videos.length} 路视频 · 接管 ${p.episode.dagger.segments.length} 次 · ${p.episode.task_result}`);$('video-key').replaceChildren(...p.videos.map(key=>{const e=document.createElement('option');e.value=key;text(e,p.video_options?.find(o=>o.key===key)?.label||key);return e;}));setVideo();$('preview').showModal();}
function setVideo(){if(!preview)return;if(preview.native)preview.annotations=preview.annotations_by_video[$('video-key').value];$('segments').replaceChildren(...preview.annotations.segments.map(s=>{const tr=document.createElement('tr');cell(tr,s.segment_index);const t=cell(tr,`${s.start_seconds.toFixed(2)}–${s.end_seconds.toFixed(2)} 秒`);t.append(button('定位',()=>{$('video').currentTime=Math.min(s.end_seconds,Math.ceil(s.start_seconds*1000)/1000);}));cell(tr,s.label);cell(tr,s.recorded_stage+' / '+s.recorded_prompt);return tr;}));$('video').src=`/api/dagger/video?item=${encodeURIComponent(preview.item)}&purpose=${preview.purpose}&key=${encodeURIComponent($('video-key').value)}`;}
$('trial-native-preview').onclick=()=>openPreview('trial-native','NATIVE').catch(e=>notice(e.message,true));
$('video-key').onchange=setVideo;$('preview-close').onclick=()=>{$('video').pause();$('preview').close();};$('preview').addEventListener('close',()=>$('video').pause());$('video').ontimeupdate=()=>{const s=preview?.annotations.segments.find(s=>$('video').currentTime>=s.start_seconds&&$('video').currentTime<s.end_seconds);text($('current-stage'),s?`第 ${s.segment_index} 段 · ${s.label} · ${s.recorded_stage}`:'');};
async function refresh(){try{render(await api('status'));await refreshTaskProgress();if($('processing-logs').open)text($('logs'),(await api('logs')).text);}catch(e){text($('server-state'),'本机服务未连接');$('server-state').className='pill error';notice(e.message,true);}}
(async()=>{try{const b=await api('bootstrap');token=b.token;cfg=b.snapshot.settings;fields(cfg);renderRecapConfig(true);renderROIProfile(cfg.roi.profile);renderPromptPresets();renderGroupPolicies();for(const p of ['BC','RECAP'])$(p).checked=cfg.purposes.includes(p);render(b.snapshot);await refreshTaskProgress();checkExportSetup();if(!b.snapshot.runtime.attached){checkServer("data_server",false);checkServer("training_server",false);}setInterval(refresh,2500);}catch(e){notice(e.message,true);}})();

for(const key of ['materialize_training','training_fps'])$(key).addEventListener('change',()=>{renderMode();checkExportSetup();});

// Match destination rows while preserving natural single-column flow.
let destinationAlignmentFrame;
function alignDestinationRows(){
 cancelAnimationFrame(destinationAlignmentFrame);
 destinationAlignmentFrame=requestAnimationFrame(()=>{
  const pairs=[['raw_root','normal_root'],['lerobot_root','recap_root']];
  const wide=window.matchMedia('(min-width:1001px)').matches;
  for(const ids of pairs){
   const labels=ids.map(id=>$(id).closest('label'));
   // Remove this pair's previous offset; earlier row offsets remain in flow.
   for(const label of labels)label.style.marginTop='';
   if(!wide||labels.some(label=>label.hidden))continue;
   const tops=labels.map(label=>label.getBoundingClientRect().top),top=Math.max(...tops);
   labels.forEach((label,i)=>{if(top-tops[i]>.5)label.style.marginTop=(12+top-tops[i])+'px';});
  }
 });
}
window.addEventListener('resize',alignDestinationRows);
const destinationObserver=new ResizeObserver(alignDestinationRows);
for(const node of document.querySelectorAll('.columns, .server, .columns .check'))destinationObserver.observe(node);
document.fonts.ready.then(alignDestinationRows);

function readGroupPolicies(){
 const result={};for(const g of 'ABCD'){result[g]={};for(const k of ['upload','convert','delete_raw'])result[g][k]=document.querySelector(`[data-group="${g}"][data-option="${k}"]`).checked;}return result;
}
function renderGroupPolicies(){
 const policies=cfg.group_policies||Object.fromEntries([...'ABCD'].map(g=>[g,{upload:cfg.upload_raw,convert:g==='A'||g==='B',delete_raw:cfg.upload_raw}]));
 for(const e of document.querySelectorAll('[data-group]'))e.checked=policies[e.dataset.group][e.dataset.option];syncGroupControls(false);
}
function syncGroupControls(running=false){
 for(const g of 'ABCD'){
  const get=k=>document.querySelector(`[data-group="${g}"][data-option="${k}"]`),upload=get('upload'),convert=get('convert'),del=get('delete_raw');
  upload.disabled=running;convert.disabled=running||g==='C';if(g==='C')convert.checked=false;
  if(!upload.checked)del.checked=false;del.disabled=running||!upload.checked;
 }
}
for(const e of document.querySelectorAll('[data-group]'))e.addEventListener('change',()=>{syncGroupControls();dirty=true;});

// Read existing task journals only; this display never controls a worker.
function renderTaskProgress(c){
 const panel=$('task-progress');panel.hidden=!c.available;if(!c.available)return;
 const state=c.running?'自动处理中':c.error?'处理异常':c.status==='COMPLETED'?'交付与归档已完成':c.status==='TRAINING28_COMPLETED_202_DEFERRED'?'训练数据已交付':'已停止';
 text($('task-progress-state'),state);$('task-progress-state').className=c.error?'pill error':'pill';
 const metrics=[['待处理录制',Math.max(0,c.total-c.native_ready)],['本机已验收母本',c.native_ready],['已下载 MCAP',c.downloaded],['已完整交付 28',c.delivered]];
 $('task-progress-metrics').replaceChildren(...metrics.map(([label,value])=>{const box=document.createElement('div');box.className='task-metric';const title=document.createElement('div'),number=document.createElement('div');title.className='task-metric-label';number.className='task-metric-value';text(title,label);text(number,value);box.append(title,number);return box;}));
 text($('task-progress-current'),`${c.current_recording||'等待本地录制'} · ${names[c.progress?.phase]||c.progress?.phase||'等待处理'}`);
 const observed=c.telemetry?.processing,download=c.telemetry?.download;
 const elapsed=observed?.phase_elapsed_s;
 const duration=elapsed==null?'':`${Math.floor(elapsed/60)}分${Math.floor(elapsed%60)}秒`;
 const rate=observed?.read_bytes_s;
 const speed=rate==null?'读取速度采样中':`当前步骤读取速度 ${(rate/1024**2).toFixed(1)} MiB/s`;
 text($('task-progress-live'),observed?.active?[duration?'本步骤已用 '+duration:'',speed,observed.files?.length?'当前文件：'+observed.files.join('，'):'当前步骤尚无打开的数据文件'].filter(Boolean).join(' · '):'当前处理进程未运行');
 $('task-progress-error').hidden=!c.error;text($('task-progress-error'),c.error);
 const mother202=c.native_202?.status==='COMPLETED'?c.native_202:null;
 const tracks=[
  ['MCAP 下载',c.downloaded,c.total,download?.rate?`当前下载：${download.recording||''} · ${download.rate} · 当前传输 ${download.percent}% · 预计剩余 ${download.eta}`:c.download_status==='DOWNLOADING'?`正在下载 ${download?.recording||''} · 等待实时速度`:'下载队列：'+c.download_status],
  ['本地母本处理',c.native_ready,c.total,'逐条转换并验收，后续生成 full / BC / RECAP'],
  ['202 母本上传',mother202?.uploaded_recordings??null,mother202?.total_recordings??null,mother202?`${mother202.verified_packages} 包已上传并验收（含原有母本）；${mother202.local_cleanup_pending?'归档收尾后清理本地载荷':'本地载荷已清理'}`:c.upload_202?'上传已启用':'暂缓上传，母本保留在本地'],
  ['28 训练交付',c.delivered,c.total,'通过 OSS 上传并校验；full、BC、RECAP 全部交付后计数']
 ];
 $('task-progress-transfers').replaceChildren(...tracks.map(([label,done,total,note])=>{const box=document.createElement('div'),heading=document.createElement('div'),count=document.createElement('span'),track=document.createElement('div'),fill=document.createElement('div'),hint=document.createElement('p');box.className='task-transfer';heading.className='task-transfer-title';text(heading,label);text(count,done===null?(c.upload_202?'已启用':'已暂停'):`${done} / ${total}`);heading.append(count);track.className='task-track';fill.className='task-fill';
  if(done!==null){const percent=total?Math.min(100,Math.max(0,done/total*100)):0;fill.style.width=percent+'%';track.setAttribute('role','progressbar');track.setAttribute('aria-label',label);track.setAttribute('aria-valuemin','0');track.setAttribute('aria-valuemax',String(total));track.setAttribute('aria-valuenow',String(done));track.append(fill);}else track.classList.add('task-paused');
  hint.className='hint';text(hint,note);box.append(heading,track,hint);return box;}));
 const clips=c.bc.filter(row=>row.pending).map(row=>`${row.date} ${row.reason} ${row.pending}/${c.bc_batch_size}`).join('；');
 text($('task-progress-batch'),`full / RECAP 每 ${c.batch_size} 条录制封包，当前 ${c.pending_full} 条母本待封批；BC 每日期、每原因累计 ${c.bc_batch_size} 次完整接管。${clips?'待封 BC：'+clips+'。':''}收尾封存余量。`);
}
async function refreshTaskProgress(){
 try{renderTaskProgress(await api('campaign'));}
 catch(error){$('task-progress').hidden=false;text($('task-progress-state'),'进度暂时不可用');text($('task-progress-error'),error.message);$('task-progress-error').hidden=false;}
}

function renderRecapConfig(reset=false){
 const local=$('recap_generation.mode').value==='local_intervention',seconds=Number($('recap_generation.negative_window_s').value);
 if(reset)$('recap-window-choice').value=seconds===1?'1':seconds===2?'2':'custom';
 $('recap-local-options').hidden=!local;$('recap-custom-window').hidden=$('recap-window-choice').value!=='custom';
 text($('recap-window-summary'),`30Hz下负反馈窗口上限 ${Math.ceil(seconds*30)} 帧；实际按有效区间和接管边界截断。`);
 text($('recap-output-summary'),`${$('recap_root').value}/${local?'local/'+(Number.isInteger(seconds)?seconds.toFixed(1):String(seconds))+'s':'views/full_episode'}/vN-YYYYMMDD（北京时间；同日新版本递增，相同配置复用）`);
}
$('recap-window-choice').onchange=()=>{if($('recap-window-choice').value!=='custom')$('recap_generation.negative_window_s').value=$('recap-window-choice').value;dirty=true;renderRecapConfig();};
for(const id of ['recap_generation.mode','recap_generation.negative_window_s','recap_root'])$(id).addEventListener('input',()=>renderRecapConfig());
$('recap-generate').onclick=async()=>{try{const s=await api('recap-generate',read(cfg));cfg=s.settings;dirty=false;fields(cfg);render(s);renderRecapConfig(true);notice('已提交RECAP数据任务；复用原轨迹和视频，不重新转换MCAP或编码视频。');}catch(e){notice(e.message,true);}};
$('recap-stop').onclick=async()=>{try{render(await api('recap-stop',{}));notice('已请求完成当前标签任务后停止。');}catch(e){notice(e.message,true);}};
function renderRecapJob(s){
 const j=s.recap_job,busy=j&&['starting','running','stopping'].includes(j.runtime.state);
 $('recap-generate').disabled=!!busy||['starting','running','stopping'].includes(s.runtime.state);$('recap-stop').disabled=!busy;
 if(j)text($('recap-job-status'),j.runtime.error||j.result?.output||`${names[j.runtime.state]||j.runtime.state} · ${j.progress.episode||'生成标签索引'}`);
 renderRecapConfig();
}
