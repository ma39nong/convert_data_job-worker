const {test}=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const vm=require('node:vm');
const path=require('node:path');

test('settings headers toggle only their own body and retain independent state',()=>{
 const bodies=new Map(['category-settings-body','advanced-conversion-body'].map(id=>[id,{hidden:true}]));
 const buttons=[...bodies.keys()].map(id=>({dataset:{panelToggle:id},attrs:{},setAttribute(k,v){this.attrs[k]=v;}}));
 const context=vm.createContext({document:{querySelectorAll(){return buttons;},getElementById(id){return bodies.get(id);}}});
 const source=fs.readFileSync(path.join(__dirname,'../src/convest/gui/static/app.js'),'utf8');
 vm.runInContext(source.replace(/init\(\);\s*$/,''),context);
 vm.runInContext('setupSettingsPanels()',context);
 for(let n=0;n<4;n++){
  buttons[0].onclick();
  assert.equal(bodies.get('category-settings-body').hidden,false);
  assert.equal(bodies.get('advanced-conversion-body').hidden,true);
  buttons[1].onclick();
  assert.equal(bodies.get('category-settings-body').hidden,false);
  assert.equal(bodies.get('advanced-conversion-body').hidden,false);
  buttons[0].onclick();
  assert.equal(bodies.get('category-settings-body').hidden,true);
  assert.equal(buttons[1].attrs['aria-expanded'],'true');
  buttons[1].onclick();
  assert.equal(bodies.get('advanced-conversion-body').hidden,true);
  assert.equal(buttons[0].attrs['aria-expanded'],'false');
 }
});
