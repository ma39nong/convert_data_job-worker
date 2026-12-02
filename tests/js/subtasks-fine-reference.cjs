const fs=require('node:fs'),vm=require('node:vm'),assert=require('node:assert/strict');
const source=fs.readFileSync('src/convest/subtasks/static/app.js','utf8'),html=fs.readFileSync('src/convest/subtasks/static/index.html','utf8');
const nodes={},storage={},sent=[];const c={state:{processMode:'fine',processProvider:'qwen',variant:'normal',workflow:'without_return',fineStrategy:'calibrated',processingModes:['coarse','fine'],processWorkers:3},$:id=>nodes[id]??={},run:fn=>fn(),localStorage:{setItem:(k,v)=>storage[k]=v},renderCatalog:()=>{},updateButtons:()=>{},dirty:()=>false,startJob:async(...args)=>sent.push(args)};vm.createContext(c);
for(const name of ['renderFineStrategy'])vm.runInContext(source.split('\n').find(l=>l.startsWith('function '+name+'(')),c);
for(const name of ['startProcessing','startRemaining'])vm.runInContext(source.split('\n').find(l=>l.startsWith('async function '+name+'(')),c);
vm.runInContext(source.split('\n').find(l=>l.startsWith("$('fineStrategy').onchange=")),c);
(async()=>{
 c.renderFineStrategy();assert.equal(nodes.fineStrategySettings.hidden,false);assert.equal(nodes.fineStrategy.value,'calibrated');
 nodes.fineStrategy.value='reference';await nodes.fineStrategy.onchange();assert.equal(c.state.fineStrategy,'reference');assert.equal(storage['subtasks-fine-strategy'],'reference');
 await c.startProcessing(['sample']);await c.startRemaining();assert.equal(sent[0][1].fine_strategy,'reference');assert.equal(sent[1][1].fine_strategy,'reference');assert.equal(sent[0][2],'process');
 c.state.job={id:'running'};c.renderFineStrategy();assert.equal(nodes.fineStrategy.disabled,true);await assert.rejects(async()=>nodes.fineStrategy.onchange(),/当前任务/);
 c.state.job=null;c.state.processMode='coarse';c.renderFineStrategy();assert.equal(nodes.fineStrategySettings.hidden,true);c.state.processMode='fine';c.state.processProvider='doubao';c.renderFineStrategy();assert.equal(nodes.fineStrategySettings.hidden,true);
 assert(html.includes('普通 Qwen · 制作参考样本')&&html.includes('保存也不会自动训练模型'));
 console.log('fine reference purpose: visible scope, persistent choice, both request payloads, running-job protection, truthful training guidance passed');
})().catch(e=>{console.error(e);process.exitCode=1;});
