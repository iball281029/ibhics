const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const html = fs.readFileSync('ibhics/manager/static/login.html', 'utf8');
const settings = fs.readFileSync('ibhics/manager/static/settings.js', 'utf8');

function providerUI(data, ok=true) {
  const hint = {hidden:true};
  const buttons = [];
  const context = vm.createContext({
    fetch: async () => ({ok, json:async()=>data}), location: {},
    document: {getElementById: id => id === 'directory-hint' ? hint : {replaceChildren(){buttons.length=0;}, append(button){buttons.push(button);}}, createElement:()=>({})}
  });
  vm.runInContext(html.slice(html.indexOf('async function renderProviders'), html.indexOf('renderProviders();')), context);
  return {hint, buttons, context};
}
test('directory hint and SSO button are driven by public providers', async () => {
  const ui = providerUI({directory:true, sso:[{name:'Sign in with Microsoft', url:'https://evil.example'}]});
  await ui.context.renderProviders();
  assert.equal(ui.hint.hidden, false);
  assert.equal(ui.buttons[0].textContent, 'Sign in with Microsoft');
  ui.buttons[0].onclick();
  assert.equal(ui.context.location.href, '/api/v1/auth/sso/start');
});
test('disabled providers leave normal local sign-in intact', async () => {
  const ui = providerUI({directory:false, sso:[]});
  await ui.context.renderProviders();
  assert.equal(ui.hint.hidden, true);
  assert.equal(ui.buttons.length, 0);
});
test('provider outage leaves local form available', async () => {
  const ui = providerUI({}, false);
  await ui.context.renderProviders();
  assert.equal(ui.buttons.length, 0);
});
function testConnectionUI(dirty, result) {
  let action, calls=0;
  const lines=[];
  const out={textContent:'',replaceChildren(){lines.length=0;},append(el){lines.push(el.textContent);}};
  const context=vm.createContext({
    settingsForm:(id, handler)=>{action=handler;},
    $: id=>id==='#directory-test-result'?out:{dataset:dirty?{dirty:'true'}:{}},
    post:async (path, body)=>{calls++;assert.equal(path,'/settings/directory/test');return result;},
    document:{createElement:()=>({})}
  });
  vm.runInContext(settings.slice(settings.indexOf('settingsForm("#directory-test",')), context);
  const form={elements:{password:{value:'password'}}};
  return {run:()=>action({get:k=>k==='password'?'password':'alice'},form),out,lines,form,calls:()=>calls};
}
test('directory test shows each success/failure and clears password', async()=>{
  const ui=testConnectionUI(false,{ok:false,steps:[{step:'Connect using TLS',ok:true},{step:'LDAP service bind',ok:false}],detail:'LDAP service bind rejected'});
  await ui.run();
  assert.deepEqual(ui.lines,['✓ Connect using TLS','✗ LDAP service bind','LDAP service bind rejected']);
  assert.equal(ui.form.elements.password.value,'');
});
test('unsaved settings block test',async()=>{
  const ui=testConnectionUI(true,{});
  await ui.run();
  assert.equal(ui.calls(),0);
  assert.match(ui.out.textContent,/Save directory settings/);
});
test('both sign-in cards expose role mappings and secrets use password inputs',()=>{
  const page=fs.readFileSync('ibhics/manager/static/index.html','utf8');
  assert.match(page,/id="directory-mappings"/);
  assert.match(page,/id="sso-mappings"/);
  assert.match(page,/name="bind_password" type="password"/);
  assert.match(page,/name="client_secret" type="password"/);
  assert.match(page,/id="sso-copy-uri"/);
});
