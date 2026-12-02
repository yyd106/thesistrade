import assert from 'node:assert/strict';
import {readFile} from 'node:fs/promises';
import vm from 'node:vm';

class Element {
  constructor(){this.children=[];this.dataset={};this.style={};this.attrs={};this.textContent='';this.hidden=false;}
  append(...children){this.children.push(...children);}
  replaceChildren(...children){this.children=children;}
  setAttribute(key,value){this.attrs[key]=value;}
  querySelectorAll(){return [];}
  addEventListener(){}
}
const nodes=new Map(),get=id=>{
  if(!nodes.has(id))nodes.set(id,new Element());
  return nodes.get(id);
};
const cn=Array.from({length:22},(_,i)=>({symbol:'sh'+(600000+i),name:'A'+i,...(i===1?{research_only:true}:{})}));
const us=['AAPL','AMZN','GOOG','META','MSFT','NVDA','TSLA'].map(t=>({symbol:'US:'+t,name:t}));
const source={at:'2026-11-24T00:30:00Z',account:{},trade_effects:{totals:{}},fixed_watchlist:cn,watchlist:cn,schedule:{manual_stock_scope:true,manual_us_stocks:us,
  slots:[],review:'18:00',collection:['08:00','12:00','20:00'],rest_collection:['20:00']},
  observation:{items:[{asset:'XAU',category:'GOLD'},{asset:'US:OLD',category:'US'},{asset:'US:AAPL',trade_plan:{id:'active',payload:{kind:'WAIT'}}}]},
  industry:{enabled:true,members:[{symbol:'sz999999'}]},portfolio:{holdings:[{symbol:'US:OLD',name:'退池旧仓',qty:1}]}};
const sent=[],ctx=vm.createContext({document:{createElement:()=>new Element(),createTextNode:text=>({textContent:text,children:[]}),addEventListener(){},getElementById:get,querySelectorAll(){return [];}},
  AbortSignal,URLSearchParams,source,sent});
const app=await readFile(new URL('../ashare/web/app.js',import.meta.url),'utf8');
vm.runInContext(app,ctx);
const run=code=>vm.runInContext(code,ctx);
const plain=v=>JSON.parse(JSON.stringify(v));
run("currentUser={role:'ADMIN'};state=source");
const parse=run('parseEditorStocks'),current=run('editorStocks(source)');
assert.equal(current.length,29);
const original=current.map(r=>r.symbol+' '+r.name).join('\n');
assert.deepEqual(plain(parse(original,source)),{watchlist:cn,manual_us_stocks:us});
assert.throws(()=>parse(original+'\nUS:aapl Duplicate',source),/重复/);
assert.throws(()=>parse(original+'\nHK:0700 腾讯',source),/格式/);
assert.throws(()=>parse(original+'\nUS:A\nUS:B\nUS:C\nUS:D',source),/10/);
assert.deepEqual(plain(parse('sh600001 锁定\nUS:brk.b Berkshire Hathaway',source)),{
  watchlist:[{symbol:'sh600001',name:'锁定',research_only:true}],manual_us_stocks:[{symbol:'US:BRK.B',name:'Berkshire Hathaway'}]});
assert.equal(parse('sh600001 锁定',source).manual_us_stocks.length,0);
assert.throws(()=>parse('US:ABC Only',source),/1 至 50/);
assert.throws(()=>parse(original,{...source,schedule:{}}),/格式/);
for(const [state,expected] of [['WAITING_CONDITIONS','等待交易条件或新证据'],['SUBSCRIPTION_REQUIRED','研究订阅需要处理'],['PENDING','等待补取资料']]){
  assert.equal(run(`recoveryTitle({state:'${state}',action:'collect'})`),expected);
}
for(const status of ['NEEDS_INPUT','WAITING_CONDITIONS','SUBSCRIPTION_REQUIRED']){
  const msg=run(`jobMessage({kind:'repair',status:'DONE',result_json:'{"status":"${status}","reason":"原任务记录的原因"}'})`);
  assert.equal(msg[0],'原任务记录的原因');
  assert.equal(msg[1],status==='SUBSCRIPTION_REQUIRED'?'error':'');
}
const rows=plain(run('filteredResearchRows(source)'));
assert.deepEqual(rows.map(r=>r.symbol),[...cn,...us].map(r=>r.symbol));
assert.equal(rows.find(r=>r.symbol==='US:AAPL').trade_plan.id,'active');
assert.equal(source.portfolio.holdings[0].qty,1);
assert.deepEqual(plain(run('availableBoards()')),['watchlist','holdings','activity']);
assert.equal(run("watchlistRefreshKind(source,'US')"),'cycle');
assert.equal(run("watchlistRefreshKind({schedule:{}},'US')"),'global_research');
assert.match(run('scheduleSummary(source.schedule)'),/08:00、12:00、20:00.*休市日 20:00/);
run('applyResearchVisibility()');assert.equal(get('dynamic-tab').hidden,true);
const contents=el=>[el.textContent,...el.children.map(contents)].join(' ');
run("observationCategory='US';renderWatchlist(source)");
assert.equal(get('observation-categories').children.length,2);
assert.match(contents(get('observation-categories')),/A股 22 美股 7/);
assert.equal(get('watchlist-refresh-button').dataset.run,'cycle');
assert.match(contents(get('stocks')),/US:AAPL/);assert.doesNotMatch(contents(get('stocks')),/US:OLD|动态发现|历史研究/);
run("observationCategory='CN';renderWatchlist(source);renderAccount(source)");
assert.match(contents(get('stocks')),/sh600001/);assert.match(contents(get('holdings')),/退池旧仓/);
const windowStatus=run("jobMessage({kind:'cycle',status:'PARTIAL',result_json:JSON.stringify({manual_window:{a_priority:true,a_cloud_ack_at:'2026-11-24T00:30:00Z',expected:{A:['a'],US:['US:ACME']},plans:{A:{a:'a1'},US:{}},us_data_gaps:['US:ACME']}})})");
assert.match(windowStatus[0],/A股组合已取得云端回执.*美股 0 \/ 1.*US:ACME/);
assert.equal(windowStatus[1],'error');
get('watchlist').value=original+'\nUS:IBM IBM';
run("api.post=async(path,body)=>{sent.push([path,body]);return {status:'APPROVAL_PENDING'};};refresh=async()=>{};");
run('submitWatchlist()');assert.equal(sent.length,0);assert.equal(get('watchlist-changes').hidden,false);
assert.match(get('save').textContent,/确认/);
run('submitWatchlist()');await new Promise(resolve=>setImmediate(resolve));
assert.equal(sent.length,1);assert.equal(sent[0][0],'/api/settings');
assert.equal(sent[0][1].manual_us_stocks.length,8);assert.equal(sent[0][1].watchlist[1].research_only,true);
assert.match(get('settings-feedback').textContent,/尚未生效/);
const target='recovery-feedback-'+cn[0].symbol;
ctx.repairCard=new Element();ctx.testSymbol=cn[0].symbol;
run("renderRecovery(repairCard,{symbol:testSymbol,recovery:{fixed_windows:true,state:'PENDING',action:'collect',why:'正文待补取'}})");
const button=ctx.repairCard.children[0].children.find(e=>e.dataset.run);
assert.equal(button.dataset.run,'cycle');assert.equal(button.dataset.symbol,undefined);
assert.match(button.textContent,/名单研究窗口/);
assert.doesNotMatch(contents(ctx.repairCard),/仅处理本股票|提前处理/);
ctx.repairButton=button;
for(const [receipt,expected] of [
  [{status:'WINDOW_INFO',job_id:null,scheduled_at:source.at,message:'全名单研究窗口为北京时间 12:00。'},/全名单研究窗口.*12:00/],
  [{status:'DONE',job_id:'existing-window',reused:true,scheduled_at:source.at},/全名单研究窗口.*已完成/],
  [{status:'QUEUED',job_id:'new-window',reused:false,scheduled_at:source.at},/全名单研究窗口.*已提交/]
]){
  ctx.receipt=receipt;
  run("api.post=async(path,body)=>{sent.push([path,body]);return receipt;};refresh=async()=>{};");
  await run('runAction(repairButton)');
  assert.deepEqual(plain(sent.at(-1)),['/api/run',{kind:'cycle'}]);
  assert.match(get(target).textContent,expected);
}
console.log('Manual A/US management, two-step submission, research lock, scope and schedule passed.');
