const {test}=require('node:test');
const assert=require('node:assert/strict');
const vm=require('node:vm');
const fs=require('node:fs');
const path=require('node:path');
function page(){
 const elements=new Map();
 const get=id=>{if(!elements.has(id))elements.set(id,{classList:{toggle(){},add(){},remove(){}},getAttribute:()=>"true",options:[{},{}]});return elements.get(id);};
 const context=vm.createContext({document:{getElementById:get,querySelector:s=>get(s),querySelectorAll:()=>[]}});
 vm.runInContext(fs.readFileSync(path.join(__dirname,'../src/convest/gui/static/app.js'),'utf8').replace(/init\(\);\s*$/,''),context);
 return {elements,get,context};
}
test('native output exposes frequency tiers and materialized variant paths while preserving legacy policies',()=>{
 const {get,context}=page();
 vm.runInContext(`var t={output_profile:'native_indexed_v2',native_root:'/train/native/scene'};renderOutputProfile(t);`,context);
 assert.equal(get('native-training-settings').hidden,true);assert.equal(get('legacy-training-settings').hidden,false);
 assert.equal(get('training_fps').disabled,false);assert.equal(get('training_fps').value,'30');
 assert.equal(get('[data-task="hand_tactile_missing_policy"]').disabled,true);
 assert.match(get('output-profile-hint').textContent,/202母本不重采样/);
 assert.match(get('robot').options[1].text,/54 \/ 54/);
 vm.runInContext(`t.output_profile='legacy_30hz_v1';renderOutputProfile(t);`,context);
 assert.equal(get('legacy-training-settings').hidden,false);assert.equal(get('[data-task="hand_tactile_missing_policy"]').disabled,false);
});
test('native journal reports separate audits, honours stopped/running controls and display clear',()=>{
 const {get,context}=page();
 vm.runInContext(`draft={tasks:[{id:'a',robot:'wuji',enabled:true,output_profile:'native_indexed_v2'}]};selected='a';
 var fixture={state:'stopped',jobs:[{route:'wuji-A',episode:'episode1',state:'converted'}],batches:[],native:{recordings:{a:{group:'A',source:'/bags/A/episode1',state:'converted',integrity:'PASSED',recorder:'PASSED',publication:'PASSED_COMPATIBILITY_VARIANT'}},batches:[]}};
 snapshot={tasks:[fixture],updated_ns:0};state=()=>fixture;renderProgress();`,context);
 assert.equal(get('start-one').disabled,false);assert.equal(get('stop-one').disabled,true);
 assert.match(get('records').innerHTML,/兼容修复版通过/);assert.match(get('records').innerHTML,/录制端 PASSED/);
 vm.runInContext(`fixture.state='running';renderProgress();`,context);
 assert.equal(get('start-one').disabled,true);assert.equal(get('stop-one').disabled,false);assert.equal(get('upload-now').disabled,false);
 vm.runInContext('clearRecordDisplay();',context);assert.doesNotMatch(get('records').innerHTML,/episode1/);
});


test('input selection routes MCAP to native and ROSbag to legacy without an output selector',()=>{
 const {context}=page();
 vm.runInContext(`var task={output_profile:'legacy_30hz_v1',training_fps:20};applyInputFormat(task,'mcap');`,context);
 assert.equal(vm.runInContext('task.output_profile',context),'native_indexed_v2');
 assert.equal(vm.runInContext('task.training_fps',context),20);
 vm.runInContext(`applyInputFormat(task,'rosbag');`,context);
 assert.equal(vm.runInContext('task.output_profile',context),'legacy_30hz_v1');
 assert.equal(vm.runInContext('task.training_fps',context),30);
 const html=fs.readFileSync(path.join(__dirname,'../src/convest/gui/static/index.html'),'utf8');
 assert.doesNotMatch(html,/id="output_profile"|data-task="output_profile"/);
});
