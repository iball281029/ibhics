const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync('ibhics/manager/static/app.js', 'utf8');
const box = {};
const data = {devices:[
  {address:'0000:01:00.0',name:'GPU <script>',vendor:'10de',device:'1234',eligibility:'ready',reason:'พร้อม',group_members:['0000:01:00.0','0000:01:00.1'],mdev_types:[{id:'nvidia-1',name:'GRID <1Q>',description:'1 GB',available_instances:2}]},
  {address:'0000:02:00.0',name:'ASPEED',vendor:'1a03',device:'2000',eligibility:'host_console',reason:'ห้ามส่งให้ VM',group_members:[],mdev_types:[]},
],guidance:'Enable IOMMU <safely>'};
const form = {id:'vm-form',pciSelection:[]};
let editable = true;
const calls=[];
const context = vm.createContext({
  structuredClone, editing:{vm:{uuid:'own',state:'stopped'}},
  esc:s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'})[c]),
  $:()=>box, canManage:()=>editable, api:async path=>{calls.push(path);return data},
  nodeFromHash:()=> 'node1',
});
vm.runInContext(source.slice(source.indexOf('function pciDeviceCard('),source.indexOf('async function updateHardwareCapabilities(')),context);
(async()=>{
  await context.loadPciPicker(form,'');
  assert.match(box.innerHTML,/เลือก node/);
  assert.equal(calls.length,0);
  await context.loadPciPicker(form,'node1');
  assert.equal(calls[0],'/nodes/node1/pci');
  assert.match(box.innerHTML,/GPU &lt;script&gt;/);
  assert.doesNotMatch(box.innerHTML,/<script>|<safely>/);
  assert.match(box.innerHTML,/value="pci" disabled/);
  assert.match(box.innerHTML,/vGPU: GRID &lt;1Q&gt; · 2 left/);
  box.onchange({target:{dataset:{pciAddress:'0000:01:00.0'},value:'pci'}});
  assert.equal(form.pciSelection[0].multifunction,true);
  assert.equal(form.pciChanged,true);
  box.onchange({target:{dataset:{pciRom:'0000:01:00.0'},value:'off'}});
  assert.equal(form.pciSelection[0].rom_bar,false);
  box.onchange({target:{dataset:{pciAddress:'0000:01:00.0'},value:'nvidia-1'}});
  assert.equal(form.pciSelection[0].kind,'mdev');
  assert.equal(form.pciSelection[0].mdev_type,'nvidia-1');
  box.onchange({target:{dataset:{pciAddress:'0000:01:00.0'},value:''}});
  assert.equal(form.pciSelection.length,0);
  form.pciSelection=[{address:'0000:01:00.0',kind:'pci'}];
  await context.loadPciPicker(form,'node2');
  assert.equal(form.pciSelection.length,0);
  editable=false;
  await context.loadPciPicker(form,'node2');
  assert.match(box.innerHTML,/data-pci-address="0000:01:00.0" disabled/);
  box.onchange({target:{dataset:{pciAddress:'0000:01:00.0'},value:'pci'}});
  assert.equal(form.pciSelection.length,0);
  await context.loadNodePci('node1');
  assert.match(box.innerHTML,/ASPEED/);
  assert.match(box.innerHTML,/vGPU GRID &lt;1Q&gt;: 2 left/);
  console.log('PCI UI checks passed');
})().catch(error=>{console.error(error);process.exitCode=1});
