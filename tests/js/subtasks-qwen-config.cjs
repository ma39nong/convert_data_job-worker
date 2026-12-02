const fs=require('node:fs'),vm=require('node:vm'),assert=require('node:assert/strict');
const source=fs.readFileSync('src/convest/subtasks/static/app.js','utf8'),html=fs.readFileSync('src/convest/subtasks/static/index.html','utf8'),nodes={},calls=[];
const c={state:{qwenReady:false},$:id=>nodes[id]??={value:'',disabled:false,textContent:'',showModal(){this.open=true;}},api:async(path,body)=>{calls.push({path,body});return {qwen:{configured:true,model:'test-model',endpoint:'https://example.invalid'}};},renderProvider:()=>{},updateButtons:()=>{}};vm.createContext(c);
for(const name of ['openQwenConfig','saveQwenConfig'])vm.runInContext(source.split('\n').find(l=>l.startsWith('async function '+name+'(')),c);
(async()=>{
 await c.openQwenConfig();assert.equal(nodes.qwenConfigDialog.open,true);assert.equal(nodes.qwenApiKey.value,'');
 nodes.qwenApiKey.value='test-only-not-a-real-key';await c.saveQwenConfig();assert.equal(c.state.qwenReady,true);assert.equal(nodes.qwenApiKey.value,'');assert.equal(nodes.saveQwenConfig.disabled,false);assert.equal(calls[1].path,'/api/qwen/config');assert.equal(calls[1].body.api_key,'test-only-not-a-real-key');assert.match(nodes.qwenConfigResult.textContent,/未发起模型请求/);
 const count=calls.length;await c.saveQwenConfig();assert.equal(calls.length,count);
 c.api=async()=>{throw Error('配置写入失败');};nodes.qwenApiKey.value='test-only-not-a-real-key';await c.saveQwenConfig();assert.equal(nodes.qwenApiKey.value,'');assert.match(nodes.qwenConfigResult.textContent,/写入失败/);
 assert(html.includes('type="password"')&&html.includes('autocomplete="off"'));
 assert(source.includes("if($('qwenConfigDialog').open){"));
 assert(!source.includes("localStorage.setItem('qwenApiKey'"));
 console.log('Qwen config: paste/save, key cleared on success and error, no blank overwrite, no request test, modal shortcut guard passed');
})().catch(e=>{console.error(e);process.exitCode=1;});
