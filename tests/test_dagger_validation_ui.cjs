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
 const ctx={$:get,text:(n,v)=>n.textContent=v,nativeMode:()=>true};vm.createContext(ctx);
 vm.runInContext(src.slice(src.indexOf('function renderMode()'),src.indexOf('async function checkExportSetup()')),ctx);
 ctx.renderMode();assert.match(get('pipeline-hint').textContent,/完整normal/);
 assert.equal(get('bc_root').label.hidden,false);assert.equal(get('training_fps').disabled,false);
 get('materialize_training').checked=false;ctx.renderMode();assert.equal(get('bc_root').label.hidden,true);
 assert.match(get('training-hint').textContent,/原生训练包/);
});

test('format selector and replacement summary are absent; saved profile still controls compatibility',()=>{
 const html=fs.readFileSync('src/convest/dagger/static/index.html','utf8');
 assert.doesNotMatch(html,/id="output_profile"|id="profile-summary"|<label>转换格式/);
 const ctx={cfg:{output_profile:'native_indexed_v2'}};vm.createContext(ctx);
 vm.runInContext(src.slice(src.indexOf('function nativeMode()'),src.indexOf('function renderMode()')),ctx);
 assert.equal(ctx.nativeMode(),true);ctx.cfg.output_profile='dagger_masked_30hz_v1';assert.equal(ctx.nativeMode(),false);
 assert.doesNotMatch(src,/\$\('output_profile'\)/);
});
