# ruff: noqa: E501
"""Exercise personal mascot visibility using the real assistant script in Node."""

import shutil
import subprocess
from pathlib import Path

import pytest

STATIC = Path(__file__).parents[1] / "ibhics/manager/static"


def test_visibility_markup():
    html = (STATIC / "index.html").read_text()
    assert html.count("data-ai-visible-toggle checked") == 3
    assert html.count('role="switch"') == 3
    assert html.index('id="ai-summon"') < html.index('class="notification-menu"')
    assert 'id="ai-launcher" hidden' in html
    assert 'localStorage.getItem("ibhics-ai-visible") === "0"' in html
    assert 'id="ai-enabled" type="checkbox"' in html
    css = (STATIC / "assistant.css").read_text()
    for contract in [
        "#ai-launcher[hidden]",
        "display:none!important",
        "prefers-reduced-motion",
        "forced-colors",
        ":focus-visible",
        "ai-summon-in .24s",
    ]:
        assert contract in css


def test_visibility_logic_in_node():
    if not shutil.which("node"):
        pytest.skip("Node.js is required")
    code = r"""
const assert = require('node:assert/strict'), vm = require('node:vm'), fs = require('node:fs');
const source = fs.readFileSync(process.argv[1], 'utf8'), locales = fs.readFileSync(process.argv[2], 'utf8');
function boot(stored=null, storageFails=false) {
 const elements={}, events={}, intervals=[], saves={}, document={hidden:false,documentElement:{clientWidth:390,clientHeight:844}};
 function el(id='') {
  const classes=new Set(), children={}, x={id,hidden:false,style:{},attrs:{},dataset:{},events:{},value:'',checked:false,lastChild:{textContent:''},
   classList:{add:k=>classes.add(k),remove:k=>classes.delete(k),contains:k=>classes.has(k),toggle(k,v){v?classes.add(k):classes.delete(k);}},
   setAttribute(k,v){this.attrs[k]=v;},addEventListener(k,f){this.events[k]=f;},
   append(){},after(child){if(child.id)elements[child.id]=child;},replaceChildren(){},remove(){},
   querySelector(s){return children[s] ||= el();},closest(){return children.label ||= el();},
   focus(){document.activeElement=this;},click(){return this.events.click?.();}};
  if(id)elements[id]=x;return x;
 }
 for(const id of ['ai-panel','ai-launcher','ai-summon','ai-chat-form','ai-chat','ai-send','ai-status','ai-enabled','ai-language','ai-actions','ai-open-settings','ai-close','ai-clear','ai-preview-context','ai-privacy','ai-visible-label'])el(id);
 elements['ai-panel'].hidden=true;elements['ai-launcher'].hidden=true;
 elements['ai-chat-form'].elements={message:el(),include_context:el()};
 const toggles=[el(),el(),el()];
 document.getElementById=id=>elements[id];document.querySelectorAll=()=>toggles;
 document.createElement=()=>el();document.addEventListener=(k,f)=>events[k]=f;
 const window={addEventListener:(k,f)=>events[k]=f};
 let storedValue=stored, calls=0, fail=false, licensed=true, delay=null;
 const localStorage={getItem(k){if(storageFails)throw Error();return k==='ibhics-ai-visible'?storedValue:null;},setItem(k,v){if(storageFails)throw Error();saves[k]=v;storedValue=v;}};
 const api=async()=>{calls++;if(delay)await delay;if(fail)throw Error('offline');return {available:licensed,licensed,enabled:true,configured:true};};
 vm.runInNewContext(locales+'\n'+source,{window,document,localStorage,innerWidth:390,innerHeight:844,
  setInterval:f=>intervals.push(f),setTimeout:()=>{},api,post:()=>{},isAdmin:()=>true,toast:()=>{},selectTab:()=>{},
  createAssistantOperations:()=>({isBusy:()=>false})});
 return {e:elements,toggles,events,intervals,saves,document,get calls(){return calls;},
  fail(v){fail=v;},license(v){licensed=v;},delay(v){delay=v;},store(v){storedValue=v;},
  change(i,v){toggles[i].checked=v;toggles[i].events.change();}};
}
const tick=async()=>{for(let i=0;i<12;i++)await Promise.resolve();};
(async()=>{
 let t=boot();await tick();
 assert(!t.e['ai-launcher'].hidden);assert(t.e['ai-summon'].hidden);assert(t.toggles.every(x=>x.checked));assert.equal(t.calls,1);
 t.change(0,false);assert.equal(t.saves['ibhics-ai-visible'],'0');assert(t.toggles.every(x=>!x.checked));assert(t.e['ai-launcher'].hidden);assert(!t.e['ai-summon'].hidden);
 const previous=t.calls;t.intervals[0]();t.events.focus();t.events.visibilitychange();assert.equal(t.calls,previous);
 await t.e['ai-summon'].click();assert(!t.e['ai-panel'].hidden);assert(!t.e['ai-launcher'].hidden);assert.equal(t.calls,previous+1);
 assert.equal(t.e['ai-launcher'].attrs['aria-expanded'],'true');assert.equal(t.e['ai-summon'].attrs['aria-expanded'],'true');
 t.e['ai-close'].click();assert(t.e['ai-panel'].hidden);assert(t.e['ai-launcher'].hidden);assert.equal(t.document.activeElement,t.e['ai-summon']);
 await t.e['ai-summon'].click();await t.e['ai-summon'].click();assert(t.e['ai-launcher'].hidden);
 t.change(1,true);await tick();await t.e['ai-launcher'].click();t.change(2,false);
 assert(!t.e['ai-panel'].hidden);assert(!t.e['ai-launcher'].hidden);assert(t.toggles.every(x=>!x.checked));
 t.e['ai-panel'].events.keydown({key:'Escape',stopPropagation(){}});assert(t.e['ai-launcher'].hidden);assert.equal(t.document.activeElement,t.e['ai-summon']);
 t.store('1');t.events.storage({key:'ibhics-ai-visible'});await tick();assert(!t.e['ai-launcher'].hidden);assert(t.toggles.every(x=>x.checked));
 t.e['ai-launcher'].click();await tick();t.e['ai-close'].click();assert.equal(t.document.activeElement,t.e['ai-launcher']);
 t.store('0');t.events.storage({key:null});assert(t.e['ai-launcher'].hidden);
 t=boot('0');await tick();assert.equal(t.calls,0);assert(t.e['ai-launcher'].hidden);
 t.e['ai-open-settings'].click();await tick();assert(!t.e['ai-panel'].hidden);t.e['ai-close'].click();
 t.license(false);await t.e['ai-summon'].click();assert(!t.e['ai-license-notice'].hidden);assert(!t.e['ai-launcher'].hidden);
 t.e['ai-license-notice'].events.keydown({key:'Escape',stopPropagation(){}});assert(t.e['ai-launcher'].hidden);
 await t.events['ibhics:explain-error']({detail:{error:'oops',help:{title:'Title',cause:'Cause',steps:['Fix']}}});assert(!t.e['ai-panel'].hidden);assert(!t.e['ai-launcher'].hidden);t.e['ai-close'].click();
 t.fail(true);await t.e['ai-summon'].click();assert(t.e['ai-panel'].hidden);assert(t.e['ai-launcher'].hidden);assert.equal(t.document.activeElement,t.e['ai-summon']);
 t.fail(false);let release;t.delay(new Promise(r=>release=r));const opening=t.e['ai-summon'].click();assert(!t.e['ai-launcher'].hidden);
 await t.e['ai-summon'].click();assert(t.e['ai-launcher'].hidden);release();await opening;assert(t.e['ai-panel'].hidden);assert(t.e['ai-launcher'].hidden);
 t=boot(null,true);await tick();assert(!t.e['ai-launcher'].hidden);t.change(0,false);assert(t.e['ai-launcher'].hidden);
 let stopped=false;t.toggles[0].closest().events.click({stopPropagation(){stopped=true;}});assert(stopped);
 t.e['ai-language'].value='th';t.e['ai-language'].events.change();assert.equal(t.e['ai-visible-label'].textContent,'แสดงน้อง ib บนหน้าจอ');
 t.e['ai-language'].value='en';t.e['ai-language'].events.change();assert.equal(t.e['ai-visible-label'].textContent,'Keep Nong ib on screen');
})().catch(err=>{console.error(err);process.exitCode=1;});
"""
    result = subprocess.run(
        ["node", "-e", code, str(STATIC / "assistant.js"), str(STATIC / "assistant-th.js")],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
