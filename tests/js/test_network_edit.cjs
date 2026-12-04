const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync('ibhics/manager/static/app.js', 'utf8');
const fn = source.slice(source.indexOf('function networkImpact('), source.indexOf('function networkContainerCount('));
const state = {
  vms: [{name:'web<script>', node:'node1', nics:[{network:'service'}]}, {name:'unaffected', nics:[{network:'default'}]}],
  containers: [{name:'ct', node:'node2', network:'default', nics:[{network:'service'}]}, {name:'other',network:'default'}]
};
const context = {state, esc: s => String(s).replaceAll('<','&lt;').replaceAll('>','&gt;')};
vm.createContext(context);
vm.runInContext(fn, context);
const html = context.networkImpact('service');
assert(html.includes('VM: web&lt;script&gt; (node1)'));
assert(html.includes('Container: ct (node2)'));
assert(html.includes('เครือข่ายของเครื่องเหล่านี้จะย้ายไป VLAN ใหม่ทันที'));
assert(!html.includes('unaffected'));
assert(!html.includes('other'));
assert.equal(context.networkImpact('missing'), '');
assert(source.includes('${networkImpact(n.name)}'));
const edit = source.match(/<button type="button" data-sw-edit=.*?>Edit<\/button>/)[0];
assert(!edit.includes('disabled'));
assert(source.includes('n.drift?.length'));
console.log('Network edit impact and drift checks passed');
