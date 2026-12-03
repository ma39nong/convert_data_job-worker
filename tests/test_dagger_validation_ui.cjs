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
