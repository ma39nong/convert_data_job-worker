const test=require('node:test'),assert=require('node:assert/strict'),fs=require('node:fs'),vm=require('node:vm');
const source=fs.readFileSync('src/convest/dagger/static/app.js','utf8');
test('builtin and named presets switch effective text without mutating saved templates',()=>{
 const nodes={};const get=id=>nodes[id]??={value:'',textContent:'',options:[],replaceChildren(...v){this.options=v;},append(v){this.options.push(v);},close(){}};
 const cfg={prompt_templates:null,prompt_presets:{},roi:{device:'cpu'},training_fps:20};
 const ctx={cfg,$:get,text:(n,v)=>n.textContent=v,document:{createElement:()=>({})},structuredClone,dirty:false,notice:()=>{}};
 vm.createContext(ctx);vm.runInContext(source.slice(source.indexOf('const defaultPrompts='),source.indexOf('function renderPromptHelp()')),ctx);
 ctx.renderPromptPresets();assert.equal(get('prompt-preset').value,'tomato');assert.equal(get('prompt-preset').options.length,1);
 const templates={goal:'My task',pickup:'Lift',harvest:'Pick',adjust:'Adjust',return:'Return'};
 for(const [k,v] of Object.entries(templates))get('prompt-text-'+k).value=v;
 get('prompt-preset-name').value='我的任务';get('save-prompt-preset').onclick();
 assert.equal(get('prompt-preset').value,'saved:我的任务');assert.equal(cfg.prompt_presets['我的任务'].goal,'My task');
 get('prompt-preset').value='tomato';get('prompt-preset').onchange();assert.match(cfg.prompt_templates.goal,/Harvest/);
 get('prompt-preset').value='saved:我的任务';get('prompt-preset').onchange();assert.equal(cfg.prompt_templates.goal,'My task');
 cfg.prompt_templates.goal='Edited current';ctx.renderPromptPresets();assert.equal(get('prompt-preset').value,'custom');assert.equal(cfg.prompt_presets['我的任务'].goal,'My task');
 assert.equal(cfg.roi.device,'cpu');assert.equal(cfg.training_fps,20);
});
