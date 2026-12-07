const test=require('node:test'),assert=require('node:assert/strict'),fs=require('node:fs'),vm=require('node:vm');
const src=fs.readFileSync('src/convest/dagger/static/app.js','utf8');
const fn=src.slice(src.indexOf('function validationSummary('),src.indexOf('function render(s)'));
const context={};vm.createContext(context);vm.runInContext(fn,context);
test('validation summary never promotes integrity or historical results to certification',()=>{
 assert.match(context.validationSummary(null),/未登记/);
 const text=context.validationSummary({source_integrity:'PASSED',dagger_business:'PASSED',recorder_conformance:'NOT_CHECKED'});
 assert.match(text,/原包完整性：通过/);assert.match(text,/录制器合规：未核验/);assert.match(text,/非native_indexed_v2/);
 assert.match(context.validationSummary({recorder_conformance:'FAILED'}),/录制器合规：不通过/);
 assert.match(context.validationSummary({recorder_conformance:'INCOMPLETE'}),/录制器合规：证据不足/);
 assert.match(context.validationSummary({output_profile:'native_indexed_v2',recorder_conformance:'NOT_CERTIFIED_DAGGER_ADMITTED'}),/录制器核验：未认证；DAgger准入通过/);
});

test('native records do not display historical custom business diagnostics',()=>{
 assert.equal(context.visibleWarnings({validation:{output_profile:'native_indexed_v2'},warnings:['缺少接管旧动作作废记录','left_arm: 人工跟随低速帧超过25%']}).length,0);
 assert.equal(context.visibleWarnings({warnings:['legacy evidence']})[0],'legacy evidence');
 assert.match(context.validationSummary({output_profile:'native_indexed_v2',recorder_conformance:'FAILED',publication_conformance:'FAILED'}),/不通过/);
});

test('layered mode exposes normal and purpose paths without speedup controls',()=>{
 const html=fs.readFileSync('src/convest/dagger/static/index.html','utf8');
 assert.doesNotMatch(html,/id="speedup_root"/);
 for(const id of ['training_fps','materialize_training','bc_root','recap_root'])assert.ok(html.includes('id="'+id+'"'));
 const nodes={};const get=id=>nodes[id]??=( {checked:id==='materialize_training',value:'',disabled:false,textContent:'',label:{hidden:false},closest(){return this.label;}} );
 const ctx={$:get,text:(n,v)=>n.textContent=v,nativeMode:()=>true,renderPromptHelp:()=>{}};vm.createContext(ctx);
 vm.runInContext(src.slice(src.indexOf('function renderMode()'),src.indexOf('async function checkExportSetup()')),ctx);
 get('image_mode').value='three';ctx.renderMode();assert.equal(get('roi-settings').hidden,true);
 get('image_mode').value='four';ctx.renderMode();assert.equal(get('roi-settings').hidden,false);assert.match(get('pipeline-hint').textContent,/完整normal/);
 assert.equal(get('bc_root').label.hidden,false);assert.equal(get('training_fps').disabled,false);
 get('materialize_training').checked=false;ctx.renderMode();assert.equal(get('bc_root').label.hidden,true);
 assert.doesNotMatch(html,/id="training-hint"/);
});

test('format selector and replacement summary are absent; saved profile still controls compatibility',()=>{
 const html=fs.readFileSync('src/convest/dagger/static/index.html','utf8');
 assert.doesNotMatch(html,/id="output_profile"|id="profile-summary"|<label>转换格式/);
 const ctx={cfg:{output_profile:'native_indexed_v2'}};vm.createContext(ctx);
 vm.runInContext(src.slice(src.indexOf('function nativeMode()'),src.indexOf('function renderMode()')),ctx);
 assert.equal(ctx.nativeMode(),true);ctx.cfg.output_profile='dagger_masked_30hz_v1';assert.equal(ctx.nativeMode(),false);
 assert.doesNotMatch(src,/\$\('output_profile'\)/);
});

test('independent reason queue UI counts interventions and retains manual threshold',()=>{
 const html=fs.readFileSync('src/convest/dagger/static/index.html','utf8');assert.match(html,/id="bc_batch_size"/);assert.doesNotMatch(html,/F01／F02／F03 分别累计/);
 const node={textContent:''},ctx={$:()=>node,text:(n,v)=>n.textContent=v,names:{completed:'已完成'}};vm.createContext(ctx);
 vm.runInContext(src.slice(src.indexOf('function renderBCQueue('),src.indexOf('async function action(kind)')),ctx);
 ctx.renderBCQueue({clips:{a:{reason:'F01_early',state:'pending'},b:{reason:'F01_early',state:'pending'},c:{reason:'F02_retry',state:'delivered'}},batches:[]});
 assert.match(node.textContent,/F01_early 待封包 2条/);assert.doesNotMatch(node.textContent,/F02_retry/);
});

test('category matrix locks C and upload/delete dependency without touching conversion',()=>{
 const nodes={};for(const g of 'ABCD')for(const k of ['upload','convert','delete_raw'])nodes[g+':'+k]={checked:true,disabled:false};
 const ctx={document:{querySelector:s=>{const g=s.match(/data-group="(.)"/)[1],k=s.match(/data-option="([^"]+)"/)[1];return nodes[g+':'+k];}}};vm.createContext(ctx);
 vm.runInContext(src.slice(src.indexOf('function syncGroupControls('),src.indexOf("for(const e of document.querySelectorAll('[data-group]'))",src.indexOf('function syncGroupControls('))),ctx);
 nodes['D:upload'].checked=false;ctx.syncGroupControls();
 assert.equal(nodes['C:convert'].checked,false);assert.equal(nodes['C:convert'].disabled,true);
 assert.equal(nodes['D:delete_raw'].checked,false);assert.equal(nodes['D:delete_raw'].disabled,true);assert.equal(nodes['D:convert'].checked,true);
 const html=fs.readFileSync('src/convest/dagger/static/index.html','utf8');assert.match(html,/<summary>各类别处理设置<\/summary>/);
 assert.doesNotMatch(html,/id="upload_raw"|id="upload_202"/);
 assert.ok(html.indexOf('id="training_fps"')<html.indexOf('id="upload_28"'));assert.ok(html.indexOf('id="upload_28"')<html.indexOf('id="materialize_training"'));
});

test('prompt controls are optional and the visible summary follows saved source',()=>{
 const html=fs.readFileSync('src/convest/dagger/static/index.html','utf8');
 const section=html.match(/<details id="training-prompt-settings">([\s\S]*?)<\/details>/)[1];
 for(const id of ['prompt_mode','open-prompt-presets','edit-prompts'])assert.ok(section.includes('id="'+id+'"'));
 assert.ok(!section.includes('id="prompt-preset"'));
 const nodes={},get=id=>nodes[id]??={value:'',textContent:''};
 const ctx={$:get,text:(n,v)=>n.textContent=v};vm.createContext(ctx);
 vm.runInContext(src.slice(src.indexOf('function renderPromptHelp()'),src.indexOf("$('prompt_mode').addEventListener")),ctx);
 get('prompt_mode').value='reason';ctx.renderPromptHelp();assert.match(get('prompt-summary').textContent,/接管原因/);
 get('prompt_mode').value='goal';ctx.renderPromptHelp();assert.match(get('prompt-summary').textContent,/不要求阶段标注/);
 const options=section.match(/<select id="prompt_mode">([\s\S]*?)<\/select>/)[1];
 assert.equal((options.match(/<option /g)||[]).length,2);assert.doesNotMatch(options,/value="(?:stage|recorded)"/);
});
