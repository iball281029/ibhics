const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync('ibhics/manager/static/settings.js','utf8');
function setup(dirty, result) {
  const classes = new Set();
  const output = {textContent:'', classList:{remove:k=>classes.delete(k),add:k=>classes.add(k),toggle:(k,on)=>on?classes.add(k):classes.delete(k)}};
  const button = {};
  const form = {dataset:dirty?{dirty:'true'}:{}};
  let calls = 0;
  const nodes = {'#notification-result':output,'#notification-test':button,'#notification-config':form};
  const context = vm.createContext({$:s=>nodes[s],post:async()=>{calls++;return result;}});
  vm.runInContext(source.slice(source.indexOf('$("#notification-test").onclick'),source.indexOf('$("#notification-test-line").onclick')),context);
  return {button,output,classes,calls:()=>calls};
}
test('SMTP ok:false displays error and re-enables button', async()=>{
  const ui = setup(false,{ok:false,message:'SMTP authentication failed'});
  await ui.button.onclick({target:ui.button});
  assert.equal(ui.calls(),1);
  assert.equal(ui.output.textContent,'SMTP authentication failed');
  assert(ui.classes.has('bp-alert'));
  assert.equal(ui.button.disabled,false);
});
test('SMTP ok:true displays success',async()=>{
  const ui=setup(false,{ok:true,message:'Test email sent'});
  await ui.button.onclick({target:ui.button});
  assert.equal(ui.output.textContent,'Test email sent');
  assert(!ui.classes.has('bp-alert'));
});
test('dirty notification form blocks SMTP request',async()=>{
  const ui=setup(true,{ok:true,message:'sent'});
  await ui.button.onclick({target:ui.button});
  assert.equal(ui.calls(),0);
  assert.match(ui.output.textContent,/Save notification settings/);
  assert(ui.classes.has('bp-alert'));
});
