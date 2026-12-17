const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

test('certificate alerts expose existing explain action in list, detail and bell',async()=>{
  const elements=new Map();
  const $=selector=>{
    if(!elements.has(selector)) elements.set(selector,{
      value:'',innerHTML:'',scrollTop:0,addEventListener:()=>{},
    });
    return elements.get(selector);
  };
  const event={id:'cert',event_id:'node.migration_cert_missing',message:'Migration certificate missing on node n1: <CA>',category:'Cluster',level:'warning',read:false};
  let data={events:[event],unread:1};
  const c=vm.createContext({window:{},$,location:{hash:'#alerts/cert'},
    enc:encodeURIComponent,when:x=>x,currentPage:()=> 'alerts',
    esc:s=>String(s??'').replace(/[&<>"']/g,x=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'})[x]),
    api:async()=>data,setTimeout:()=>{},setInterval:()=>{},
  });
  vm.runInContext(fs.readFileSync('ibhics/manager/static/alerts.js','utf8'),c);
  await c.window.Alerts.refresh();
  for(const selector of ['#alerts-list','#alert-detail','#notification-list']){
    const html=$(selector).innerHTML;
    assert.match(html,/data-error-explain="node.migration_cert_missing: Migration certificate missing on node n1: &lt;CA&gt;"/);
    assert.doesNotMatch(html,/<CA>/);
  }
  // The bell action is outside the navigation link, so it can open the help card.
  assert.match($('#notification-list').innerHTML,/<\/a><button[^>]+data-error-explain/);
  data={events:[{...event,event_id:'node.offline',read:true}],unread:0};
  await c.window.Alerts.refresh();
  for(const selector of ['#alerts-list','#alert-detail','#notification-list']){
    assert.doesNotMatch($(selector).innerHTML,/data-error-explain/);
  }
});
