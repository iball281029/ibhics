const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const {card, connections} = require('../../ibhics/manager/static/fileshares.js');
const share = {name:'team', protocols:['smb','nfs'], smb_address:'\\\\172.16.12.106\\team',
  address:'172.16.12.106', nfs_address:'172.16.12.106:/srv/gateway-exports/virtualstorage/.ibhics-shares/team',
  smb_users:['alice'], nfs_clients:['192.168.1.0/24'], nfs_gid:123456, soft_limit_gb:1,
  read_only:true, scope:'virtualstorage', description:'<img src=x onerror=alert(1)>'};
assert.equal(connections(share).mac,'smb://172.16.12.106/team');
const html = card(share,{used_bytes:2*1024**3,warning:'100%'},true);
assert(html.includes('value="100"')); assert(html.includes('Read only'));
assert(html.includes('100% of soft limit')); assert(html.includes('ibs-alice'));
assert(html.includes('&lt;img')); assert(!html.includes('<img'));
assert(html.includes('Copy SMB')); assert(html.includes('Copy NFS'));
assert(!card(share,null,false).includes('data-fs-delete'));
assert(card(share,null,false).includes('Pending measurement'));
assert(!card({...share,protocols:['nfs']},null,false).includes('Copy SMB'));
assert(!card({...share,protocols:['smb']},null,false).includes('Copy NFS'));
// Exercise the real navigation script with a minimal DOM, including keyboard access.
const tabs = ['virtual','local','iso','shares'].map(name => ({dataset:{storageTab:name},
  attrs:{},setAttribute(key,value){this.attrs[key]=value;},focus(){this.focused=true;}}));
const panels = tabs.map(tab => ({dataset:{storagePanel:tab.dataset.storageTab},hidden:false}));
const handlers = {}, navHandlers = {};
let rendered=0;
const context = {location:{hash:'#storage/shares'}, window:{FileSharesUI:{render(){rendered++;}},
  VirtualStorageUI:{selectTab(){}},addEventListener(name,fn){handlers[name]=fn;}},
  document:{hidden:false,body:{classList:{toggle(){}}},addEventListener(){},
    querySelectorAll(selector){return selector.includes('data-storage-tab')?tabs:panels;},
    getElementById(id){return {addEventListener(name,fn){if(id==='storage-tabs')navHandlers[name]=fn;}};}}};
vm.runInNewContext(fs.readFileSync('ibhics/manager/static/storage-navigation.js','utf8'),context);
assert.equal(rendered,1); assert.equal(tabs[3].attrs['aria-selected'],'true');
assert.equal(panels[3].hidden,false); assert(panels.slice(0,3).every(p=>p.hidden));
navHandlers.keydown({target:tabs[2],key:'ArrowRight',preventDefault(){}});
assert.equal(context.location.hash,'storage/shares'); assert(tabs[3].focused);
const page=fs.readFileSync('ibhics/manager/static/index.html','utf8');
assert(page.includes('aria-controls="storage-panel-shares"'));
for(const step of ['0','1','2']) assert(page.includes(`data-fs-step="${step}"`));
assert(page.includes('type="password"')); assert(page.includes('autocomplete="new-password"'));
console.log('File shares cards, escaping, connections, navigation and wizard structure passed');
