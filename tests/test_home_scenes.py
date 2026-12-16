# ruff: noqa: E501
"""Home overview: safe models/markup, studio geometry and camera composition."""

import shutil
import subprocess
from pathlib import Path

import pytest

STATIC = Path(__file__).parents[1] / "ibhics/manager/static"


def run_node(code):
    if not shutil.which("node"):
        pytest.skip("Node.js required for home scene checks")
    result = subprocess.run(["node", "-e", code, str(STATIC)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_scenes_models_and_safe_markup():
    run_node(r"""
const assert=require('node:assert/strict');
const H=require(process.argv[1]+'/home-scenes.js');
const StorageView=require(process.argv[1]+'/storage-view.js');
const malicious='<img onerror="alert(1)" src=x>';
const members=[0,1,2].map(i=>({name:'node'+i,display_name:i===0?malicious:'Node '+i,role:'compute',healthy:i!==1}));
members.push({name:'arbiter',role:'witness',healthy:true});
const model={cluster:{name:malicious,members,quorum:true,ha_capable:true},
 vms:Array.from({length:8},(_,i)=>({name:i===0?malicious:'VM '+i,node:'node'+(i%3),state:i===7?'stopped':'running',os_type:'windows'})),
 networks:[{name:malicious,vlan:12}],summaries:{},totals:{cpus:96,sockets:6,cores:48,mem:531558.4},
 pools:StorageView.pools(members.slice(0,3).flatMap(n=>[{name:'Shared',node:n.name,storage_id:'shared',scope:'shared',capacity_gb:6766,allocation_gb:647},{name:'Local',node:n.name,scope:'local',capacity_gb:500,allocation_gb:50}]))};
const all=Object.values(H).map(fn=>fn(model));
for(const html of all){
 assert(!/<img\b|onerror="|NaN|undefined/.test(html));
 assert(html.includes('&lt;img onerror=&quot;'));
 assert.equal(html,Object.values(H)[all.indexOf(html)](model),'pure deterministic output');
}
assert(all[0].includes('+4 more'));
assert(all[1].includes('Offline node'));assert(all[1].includes('hs-offline'));
assert(!all[1].includes('Uplink / Internet'));
assert(H.network({...model,uplink:true}).includes('Uplink / Internet'));
assert(all[2].includes('3 nodes + witness'));assert(all[2].includes('3 of 4 votes'));
assert(all[2].includes('Witness · quorum vote only'));
assert.equal((all[2].match(/Shared<\/b>/g)||[]).length,1,'shared mount deduplicated');
assert(all[2].includes('href="#node/node0"'));assert(all[2].includes('href="#storage"'));
const joined=all.join('');const ids=[...joined.matchAll(/\bid="([^"]+)"/g)].map(m=>m[1]);
assert.equal(new Set(ids).size,ids.length,'all scene IDs unique');
for(const ref of joined.matchAll(/url\(#([^)]*)\)/g)) assert(ids.includes(ref[1]),'gradient exists: '+ref[1]);
const repeated=H.compute({...model,instanceId:'second'});assert(!ids.includes(repeated.match(/id="([^"]+)"/)[1]));
const changed=H.compute({...model,summaries:{node0:{cpu_percent:30}},totals:{...model.totals,cpuPct:30}});
assert.equal(changed,all[0],'unrelated metric polling must not restart compute animation');
const vmPositions=[...all[0].matchAll(/<title>([^<]*)<\/title>/g)].map(m=>m[1]);
assert(!vmPositions.includes('VM 7'),'running VMs selected first');
""")


def test_empty_standalone_many_and_unknown_metrics():
    run_node(r"""
const assert=require('node:assert/strict'), H=require(process.argv[1]+'/home-scenes.js');
for(const size of [0,1,8]) {
 const m={cluster:{members:Array.from({length:size},(_,i)=>({name:'n'+i,role:'compute',healthy:true})),quorum:true},vms:[],networks:[],summaries:{},pools:[]};
 const html=Object.values(H).map(f=>f(m)).join('');
 assert(!/NaN|undefined/.test(html));assert(html.includes('No VMs yet'));assert(html.includes('No networks reported'));
 assert(html.includes('No storage pools reported'));assert(html.includes('—'));
 if(size===1){assert(html.includes('1 node</b>'));assert(!html.includes('Witness ·'));}
}
const m={cluster:{members:[{name:'local-node',role:'compute',healthy:true}]},pools:[{name:'Local disk',node:'local-node',shared:false,capacity_gb:100,allocation_gb:20}]};
assert(H.cluster(m).includes('Local · 20 / 100 GB'));
const nets=H.network({networks:Array.from({length:7},(_,i)=>({name:'net'+i,vlan:i}))});
assert(nets.includes('+3 more networks'));assert(!nets.includes('net4</text>'));
const many={cluster:{members:[{name:'n',role:'compute',healthy:true}]},vms:Array.from({length:12},(_,i)=>({name:'v'+i,node:'n',state:i%2?'running':'stopped'}))};
assert(H.cluster(many).includes('+10 more'));assert(H.compute(many).includes('+8 more'));
assert(H.cluster({cluster:{members:[],quorum:false}}).includes('No quorum'));
""")


def test_home_integration_refresh_fallback_and_animation_identity():
    run_node(r"""
const assert=require('node:assert/strict'), fs=require('node:fs'), src=fs.readFileSync(process.argv[1]+'/app.js','utf8');
const start=src.indexOf('const homeSceneMarkup'), end=src.indexOf('function renderHome()',start);
let writes=0; const element={set innerHTML(v){writes++;this.value=v;}};
const $=()=>element;
eval(src.slice(start,end)+'\nupdateHomeScene("x","first"); updateHomeScene("x","first"); assert.equal(writes,1); updateHomeScene("x","changed"); assert.equal(writes,2);');
const home=src.split('if (page === "home") {')[1].split('if (page === "compute")')[0];
assert(home.includes('load("networks").catch(() => { state.networks = []; })'));
assert(home.includes('renderHome()'));
const html=fs.readFileSync(process.argv[1]+'/index.html','utf8');
assert(html.indexOf('home-scenes.js')<html.indexOf('src="app.js"'));
assert(html.indexOf('home-scenes.css')>html.indexOf('light-theme.css'));
for(const old of ['cluster-box','topology-strip','home-cluster-name','infra-state'])assert(!html.includes('id="'+old+'"'));
""")


def test_home_network_permission_failure_is_nonfatal():
    run_node(r"""
const assert=require('node:assert/strict'), fs=require('node:fs'), source=fs.readFileSync(process.argv[1]+'/app.js','utf8');
const refreshSource=source.slice(source.indexOf('const refreshing = new Set();'),source.indexOf('// ---------- home ----------'));
const $=()=>null, document={querySelector:()=>null}, state={cluster:{},networks:[{name:'stale'}]};
const location={hash:'#home'}, currentPage=()=> 'home', homeReady=()=>false; let pageVisit=0;
const loadCluster=async()=>{}, renderTasks=()=>{}, loadHomeHistory=async()=>{}, fillSelects=()=>{}, syncJobsPoll=()=>{};
let renders=0; const renderHome=()=>{renders++;};
let failure=403;
const load=async (...names)=>{if(names.includes('networks'))throw Object.assign(new Error('Network API unavailable'),{status:failure});};
eval(refreshSource+`\n(async()=>{await refresh('home');assert(renders>=1);assert.deepEqual(state.networks,[]);failure=500;state.networks=[{name:'stale'}];await refresh('home');assert(renders>=2);assert.deepEqual(state.networks,[]);})().catch(e=>{console.error(e);process.exitCode=1;});`);
""")


def test_scene_kit_geometry_and_layout():
    if not shutil.which("node"):
        pytest.skip("Node.js required for geometry smoke test")
    root = STATIC.parents[2]
    result = subprocess.run(
        ["node", "--loader", "./tests/scene-kit-loader.mjs", "tests/home-scene-layout.mjs"],
        cwd=root,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr


def test_studio_integration_and_continuous_cluster():
    run_node(r"""
const assert=require('node:assert/strict'),fs=require('node:fs'),H=require(process.argv[1]+'/home-scenes.js');
const html=fs.readFileSync(process.argv[1]+'/index.html','utf8');
assert(html.includes('type="module" src="home-hero3d.js"'));
for(const old of ['nexus-alt-home','nexus-parallax','nexus-stack','nexus-3d-cap'])assert(!html.includes('class="'+old));
const panel=H.cluster({cluster:{quorum:true,members:[{name:'node',healthy:true,role:'compute'}]},vms:[{name:'Development-workspace-long-name',node:'node',os_type:'windows'}],pools:[{name:'Shared',shared:true,capacity_gb:100,allocation_gb:10},{name:'Local',node:'node',capacity_gb:50,allocation_gb:5}]});
assert(panel.includes('Development-workspace-long-name'));
assert.equal((panel.match(/class="hs-row-label/g)||[]).length,3);
assert.equal((panel.match(/class="hs-fact"/g)||[]).length,4);
assert(panel.indexOf('class="hs-shared"')<panel.indexOf('class="hs-local-line"'));
assert(!panel.includes('hs-node-tier'));
""")


def test_home_picture_opens_the_live_map():
    html = (STATIC / "index.html").read_text()
    visual = html[html.index('class="nexus-visual"') : html.index('class="home-scene-selector"')]
    assert 'class="nexus-open-map" href="#fabric"' in visual
    assert 'id="fabric-canvas"' in html and 'id="fx-back"' in html
