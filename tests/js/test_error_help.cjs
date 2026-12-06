const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync('ibhics/manager/static/app.js', 'utf8');
const guide = {code:'memory', title:'RAM <full>', cause:'No <RAM>', steps:['Choose <node>', 'Retry'],
  fix:{kind:'navigate', label:'Fix it', hash:'#cluster'}};
function setup() {
  const cards = [], calls = [], events = [];
  let handler, accepted = false;
  const c = vm.createContext({
    Error, JSON, String, Promise, location:{hash:''},
    esc:s=>String(s ?? '').replace(/[&<>"']/g, x=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'})[x]),
    document:{addEventListener:(name, fn)=>{handler=fn},createElement:()=>({})},
    $:()=>({append:el=>cards.push(el)}),
    api:async(path, options)=>{calls.push({path,options})},
    post:async(path,body)=>{calls.push({path,body});return guide},
    confirm:()=>accepted, toast:()=>{},
    navigator:{clipboard:{writeText:async text=>{calls.push({copy:text})}}},
    window:{dispatchEvent:event=>events.push(event)},
    CustomEvent:class {constructor(type,init){this.type=type;this.detail=init.detail}},
    ApprovalPending:class extends Error {},
  });
  vm.runInContext(source.slice(source.indexOf('// ---------- actionable errors'), source.indexOf('// ---------- end actionable errors')), c);
  return {c,cards,calls,events,accept:()=>{accepted=true},click:async(action,value,extras={})=>{
    const button={dataset:{[action]:value,...extras},hasAttribute:name=>name===action.replace(/[A-Z]/g,m=>'-'+m.toLowerCase()).replace(/^error/,'data-error')};
    await handler({target:{closest:()=>button},stopPropagation:()=>{}});
  }};
}
test('card escapes detail, labels, steps and JSON attributes; tasks include recovery',()=>{
  const {c}=setup();
  const html=c.errorHelpHtml(guide,'<img src=x onerror=evil()>',true);
  assert.match(html,/RAM &lt;full&gt;/);
  assert.match(html,/Choose &lt;node&gt;/);
  assert.match(html,/<ol>/);
  assert.match(html,/data-error-close/);
  assert.match(html,/Ask น้อง ib/);
  assert.match(html,/Copy details/);
  assert.doesNotMatch(html,/<img|<full>|<node>/);
  assert.match(c.taskErrorHelp({state:'failed',help:guide,error:'oops'}),/How to fix/);
  assert.equal(c.taskErrorHelp({state:'done',help:guide}),'');
});
test('fail uses response help without another request; fallback calls local catalog',async()=>{
  const {c,cards,calls}=setup();
  await c.fail(Object.assign(new Error('detail'),{help:guide}));
  assert.equal(calls.length,0); assert.equal(cards.length,1);
  assert.match(cards[0].innerHTML,/data-error-close/);
  await c.fail(new Error('unrecognized'));
  assert.equal(calls[0].path,'/assistant/explain');
  assert.equal(calls[0].body.error,'unrecognized');
});
test('navigate is local; API fix requires confirmation and restricts unsafe actions',async()=>{
  const {c,calls,accept}=setup();
  await c.runErrorFix(guide.fix); assert.equal(c.location.hash,'#cluster');
  const fix={kind:'api',method:'POST',path:'/nodes/node1/maintenance',body:{on:false},label:'Exit maintenance'};
  await c.runErrorFix(fix); assert.equal(calls.length,0);
  accept(); await c.runErrorFix(fix); assert.equal(calls[0].path,fix.path);
  assert.deepEqual(JSON.parse(calls[0].options.body),{on:false});
  await assert.rejects(c.runErrorFix({...fix,path:'/vms/uuid/delete'}));
  await assert.rejects(c.runErrorFix({...fix,body:{on:true}}));
  await assert.rejects(c.runErrorFix({kind:'navigate',hash:'javascript:evil()'}));
});
test('Ask opens assistant through event without submitting operations; Copy uses original detail',async()=>{
  const {click,calls,events}=setup();
  await click('errorAsk','raw error',{errorGuide:JSON.stringify(guide)});
  assert.equal(events[0].type,'ibhics:explain-error');
  assert.equal(events[0].detail.error,'raw error');
  assert.equal(calls.length,0);
  await click('errorCopy','raw <error>');
  assert.equal(calls[0].copy,'raw <error>');
});
test('API Error preserves message and attaches structured help',async()=>{
  const c=vm.createContext({fetch:async()=>({ok:false,status:409,json:async()=>({detail:'original',help:guide})}),Error});
  vm.runInContext(source.slice(source.indexOf('async function api('),source.indexOf('const post =')),c);
  await assert.rejects(c.api('/example'),error=>error.message==='original' && error.help===guide && error.status===409);
});

test('network failure still shows useful local guidance instead of a plain toast',async()=>{
  const {c,cards}=setup();
  c.post=async()=>{throw new Error('offline')};
  await c.fail(new Error('Failed to fetch'));
  assert.equal(cards.length,1);
  assert.match(cards[0].innerHTML,/<ol>/);
  assert.match(cards[0].innerHTML,/Failed to fetch/);
  assert.match(cards[0].innerHTML,/Copy details/);
});
