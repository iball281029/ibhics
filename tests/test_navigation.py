# ruff: noqa: E501
"""Navigation destinations, role boundaries and keyboard/persistence behavior."""

import shutil
import subprocess
from html.parser import HTMLParser
from pathlib import Path

import pytest

STATIC = Path(__file__).parents[1] / "ibhics/manager/static"
DESTINATIONS = [
    "home",
    "compute",
    "containers",
    "templates",
    "storage",
    "network",
    "cluster",
    "backup",
    "migrate",
    "activity",
    "tasks",
    "alerts",
    "terminal",
    "system",
]


class NavigationTree(HTMLParser):
    def __init__(self):
        super().__init__()
        self.inside = False
        self.links = []
        self.groups = []
        self.heading = False
        self.symbols = set()
        self.icons = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "symbol":
            self.symbols.add(attrs["id"])
        if tag == "nav" and attrs.get("id") == "menu":
            self.inside = True
            assert attrs["aria-label"] == "Main navigation"
            assert "hidden" not in attrs
        if self.inside and tag == "a":
            self.links.append(attrs)
        if self.inside and tag == "use":
            self.icons.append(attrs["href"][1:])
        if self.inside and tag == "h2":
            self.heading = True
            self.groups.append("")

    def handle_endtag(self, tag):
        if tag == "nav":
            self.inside = False
        if tag == "h2":
            self.heading = False

    def handle_data(self, data):
        if self.heading:
            self.groups[-1] += data


def test_destinations_groups_roles_and_icons():
    tree = NavigationTree()
    tree.feed((STATIC / "index.html").read_text())
    assert [a["data-page"] for a in tree.links] == DESTINATIONS
    assert [a["href"] for a in tree.links] == ["#" + p for p in DESTINATIONS]
    assert tree.groups == ["WORKLOADS", "INFRASTRUCTURE", "PROTECTION", "SYSTEM"]
    assert [a["data-page"] for a in tree.links if "admin-only" in a["class"]] == ["terminal"]
    assert all(icon in tree.symbols for icon in tree.icons)
    assert len(tree.icons) == len(DESTINATIONS)


def test_obsolete_menu_removed_and_responsive_contract():
    source = "".join(
        (STATIC / f).read_text()
        for f in [
            "index.html",
            "app.js",
            "app.css",
            "spatial.css",
            "command.css",
            "future.css",
            "light-theme.css",
        ]
    )
    for old in [
        "rail-toggle",
        "spatial-scrim",
        "orbit-more",
        "orbit-item",
        "CONTROL / PLANE",
        "setRailExpanded",
        "rail-expanded",
    ]:
        assert old not in source
    css = (STATIC / "navigation.css").read_text()
    for feature in [
        "232px",
        "68px",
        "nav-pulse",
        "max-width:700px",
        "overflow-y:auto",
        "min-height:44px",
        "prefers-reduced-motion",
        "forced-colors",
        ":focus-visible",
    ]:
        assert feature in css
    assert "MainNavigation.activate(page)" in (STATIC / "app.js").read_text()


def test_navigation_logic_in_node():
    if not shutil.which("node"):
        pytest.skip("Node.js is required")
    code = r"""
const assert = require('node:assert/strict'), vm = require('node:vm'), fs = require('node:fs');
function boot(width, stored=null, storageFails=false) {
 const events={}, media=[], saves={}, elements={}, links=[];
 const document={body:{style:{overflow:'clip'}}, activeElement:null, addEventListener:(k,f)=>events[k]=f};
 function el(id) {
  const classes=new Set(); const x={id,hidden:false,attrs:{},dataset:{},events:{},disabled:false,
   classList:{add:k=>classes.add(k),contains:k=>classes.has(k),toggle(k,v){if(v===undefined)v=!classes.has(k);v?classes.add(k):classes.delete(k);return v;},remove:k=>classes.delete(k)},
   setAttribute(k,v){this.attrs[k]=v;},removeAttribute(k){delete this.attrs[k];},
   addEventListener(k,f){this.events[k]=f;},getClientRects:()=>[{}],focus(){document.activeElement=this;},
   querySelector:()=>({textContent:''}),querySelectorAll:()=>[]};elements[id]=x;return x;
 }
 document.body.classList=el('body').classList;
 for(const id of ['main-sidebar','menu','navigation-open','navigation-close','navigation-collapse','navigation-scrim','navigation-health','navigation-tip','shell','ai-launcher','ai-panel'])el(id);
 for(const page of ['home','compute','cluster','activity','tasks','alerts']) {const a=el(page);a.dataset.page=page;links.push(a);}
 elements.menu.querySelectorAll=()=>links;
 elements['main-sidebar'].querySelectorAll=()=>[elements['navigation-close'],...links];
 document.getElementById=id=>elements[id];document.querySelector=s=>elements[s.slice(1)];
 const matchMedia=q=>{const m={matches:q.includes('max-width')?width<=700:width>=1200,addEventListener:(k,f)=>m.change=f};media.push(m);return m;};
 const window={}; const localStorage={getItem:()=>{if(storageFails)throw Error();return stored;},setItem:(k,v)=>{if(storageFails)throw Error();saves[k]=v;}};
 vm.runInNewContext(fs.readFileSync(process.argv[1],'utf8'),{window,document,matchMedia,localStorage});
 return {api:window.MainNavigation,document,e:elements,events,media,saves};
}
let t=boot(1440);assert(!t.document.body.classList.contains('navigation-compact'));
t.e['navigation-collapse'].events.click();assert(t.document.body.classList.contains('navigation-compact'));
assert.equal(t.saves['ibhics-navigation-compact-v1'],'true');
assert(boot(1440,'true').document.body.classList.contains('navigation-compact'));
assert(boot(1024).document.body.classList.contains('navigation-compact'));
assert(!boot(1024,'false').document.body.classList.contains('navigation-compact'));
assert.equal(boot(1440,'true').e['navigation-collapse'].attrs['aria-label'],'Expand menu');
boot(1440,null,true).e['navigation-collapse'].events.click();
for (const [page,destination] of Object.entries({vm:'compute',node:'cluster',recycle:'compute',fabric:'home',tasks:'tasks',alerts:'alerts'})) {
 t.api.activate(page);assert.equal(t.e[destination].attrs['aria-current'],'page');
 assert.equal(Object.values(t.e).filter(e=>e.attrs['aria-current']==='page').length,1);
}
t=boot(390);assert(t.e['main-sidebar'].hidden);t.document.activeElement=t.e['navigation-open'];
t.e['navigation-open'].events.click();assert(!t.e['main-sidebar'].hidden);assert.equal(t.document.body.style.overflow,'hidden');
assert.equal(t.e['main-sidebar'].attrs['aria-modal'],'true');assert(t.e.shell.inert);
assert.equal(t.document.activeElement.id,'navigation-close');
let prevented=false;t.events.keydown({key:'Tab',shiftKey:true,preventDefault(){prevented=true;}});
assert(prevented);assert.equal(t.document.activeElement.id,'alerts');
t.events.keydown({key:'Tab',shiftKey:false,preventDefault(){}});assert.equal(t.document.activeElement.id,'navigation-close');
t.events.keydown({key:'Escape',preventDefault(){}});assert(t.e['main-sidebar'].hidden);
assert.equal(t.document.activeElement.id,'navigation-open');assert.equal(t.document.body.style.overflow,'clip');assert(!t.e.shell.inert);
t.api.open();t.e['navigation-scrim'].events.click();assert(t.e['main-sidebar'].hidden);
t.api.open();t.e.menu.events.click({target:{closest:()=>({})}});assert(t.e['main-sidebar'].hidden);
t.api.open();t.media[0].matches=false;t.media[0].change();assert(!t.e['main-sidebar'].hidden);assert.equal(t.document.body.style.overflow,'clip');
t.api.health({});assert(t.e['navigation-health'].hidden);t.api.health({quorum:false});assert.equal(t.e['navigation-health'].textContent,'● Cluster quorum lost');
"""
    result = subprocess.run(
        ["node", "-e", code, str(STATIC / "navigation.js")], capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr
