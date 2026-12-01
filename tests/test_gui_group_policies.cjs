const {test}=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const vm=require('node:vm');
const path=require('node:path');

function page() {
 const nodes=new Map();
 const checks=['A','B','C','D'].flatMap(group=>['upload','convert','delete_raw'].map(option=>({dataset:{group,option}})));
 const context=vm.createContext({document:{
   getElementById(id) {if(!nodes.has(id))nodes.set(id,{});return nodes.get(id);},
   querySelectorAll(selector) {return selector==='[data-group]'?checks:[];},
 }});
 vm.runInContext(fs.readFileSync(path.join(__dirname,'../src/convest/gui/static/app.js'),'utf8').replace(/init\(\);\s*$/,''),context);
 vm.runInContext(`draft={tasks:[{id:'one',source:'/input/scene',delete_raw:false}]};selected='one';renderGroupPolicies();`,context);
 return {context,nodes,checks};
}

test('matrix migrates legacy choices, disables C conversion and reflects combined ABD count',()=>{
 const {context,nodes,checks}=page();
 assert.equal(checks.find(x=>x.dataset.group==='C'&&x.dataset.option==='convert').disabled,true);
 assert.equal(checks.find(x=>x.dataset.group==='D'&&x.dataset.option==='convert').checked,false);
 assert.equal(nodes.get('batch-count-label').textContent,'累计上传条数（A+B 合计）');
 vm.runInContext(`current().group_policies=categoryPolicies(current());current().group_policies.D.convert=true;renderGroupPolicies();`,context);
 assert.equal(nodes.get('batch-count-label').textContent,'累计上传条数（A+B+D 合计）');
 assert.match(nodes.get('category-badge').textContent,/转换 A\/B\/D/);
});

test('archive-only hides count and upload-off greys deletion without disabling conversion',()=>{
 const {context,nodes,checks}=page();
 vm.runInContext(`current().group_policies=categoryPolicies(current());current().group_policies.A.upload=false;renderGroupPolicies();`,context);
 assert.equal(checks.find(x=>x.dataset.group==='A'&&x.dataset.option==='delete_raw').disabled,true);
 assert.equal(checks.find(x=>x.dataset.group==='A'&&x.dataset.option==='convert').disabled,false);
 vm.runInContext(`current().source='/input/scene/C';renderGroupPolicies();`,context);
 assert.equal(nodes.get('batch-size-settings').hidden,true);
 assert.equal(nodes.get('category-badge').textContent,'原包 C · 转换 未启用');
});
