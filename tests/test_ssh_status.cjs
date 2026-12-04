const {test}=require('node:test');
const assert=require('node:assert/strict');
const vm=require('node:vm');
const fs=require('node:fs');
const source=fs.readFileSync('src/convest/gui/static/ssh-status.js','utf8');
function page(storage,now=100000){const context={window:{sessionStorage:storage},Date:class extends Date{static now(){return now;}}};vm.runInNewContext(source,context);return context.window.SSHStatus;}
function storage(){const data=new Map();return {getItem:k=>data.get(k)||null,setItem:(k,v)=>data.set(k,v)};}
const target={host:'202',user:'user',port:22};
test('navigation shares results only for the exact endpoint; manual test refreshes',async()=>{
 const shared=storage();let calls=0;const send=async()=>{calls++;return {rsync:true};};
 await page(shared).check(target,send);
 const other=page(shared);assert.equal((await other.check(target,send)).result.rsync,true);assert.equal(calls,1);
 await other.check(target,send,true);assert.equal(calls,2);
 for(const changed of [{host:'28'},{user:'other'},{port:28}]){assert.equal(other.get({...target,...changed}),null);}
 await page(shared,160001).check(target,send);assert.equal(calls,3);
});
test('failures and missing rsync survive navigation without becoming success',async()=>{
 const shared=storage();let calls=0;
 await page(shared).check(target,async()=>{calls++;throw Error('offline');});
 const failed=await page(shared).check(target,async()=>{calls++;return {};});assert.equal(failed.ok,false);assert.equal(failed.error,'offline');assert.equal(calls,1);
 await page(shared).check(target,async()=>({rsync:false}),true);
 assert.equal(page(shared).get(target).result.rsync,false);
});
test('unavailable or corrupt session storage never prevents real checks',async()=>{
 for(const shared of [{getItem(){throw Error('blocked');},setItem(){throw Error('blocked');}},{getItem(){return '{';},setItem(){}}]){
  assert.equal((await page(shared).check(target,async()=>({rsync:true}))).result.rsync,true);
 }
});
