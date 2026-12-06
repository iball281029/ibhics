const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const app = fs.readFileSync('ibhics/manager/static/app.js', 'utf8');

test('replication source changes update the column heading with the rendered rows', () => {
  const elements = new Map();
  let wizard;
  const context = vm.createContext({
    $: selector => {
      if (!elements.has(selector)) elements.set(selector, {});
      return elements.get(selector);
    },
    wizard: (_id, spec) => { wizard = spec; return spec; },
    esc: value => String(value),
  });
  vm.runInContext(app.slice(app.indexOf('const importFromFiles ='), app.indexOf('function importChosen()')), context);
  vm.runInContext(app.slice(app.indexOf('const importWiz = wizard('), app.indexOf('$("#import-pick-vms").onchange')), context);
  vm.runInContext(`Object.assign(importBatch, {
    source: 'uploads', replication: true,
    vms: [{ref: 'disk.ova', name: 'uploaded VM', state: '', disks_gb: [1]}]
  });`, context);
  wizard.show(1);
  assert.equal(elements.get('#import-power-col').textContent, 'Source');
  assert.match(elements.get('#import-pick-vms').innerHTML, /OVA file/);

  vm.runInContext(`Object.assign(importBatch, {
    source: 'ESX01',
    vms: [{ref: 'server', name: 'server', state: 'running', disks_gb: [40]}]
  });`, context);
  wizard.show(1);
  assert.equal(elements.get('#import-power-col').textContent, 'Power');
  assert.match(elements.get('#import-pick-vms').innerHTML, /running/);

  vm.runInContext("Object.assign(importBatch, {source: 'uploads', vms: []});", context);
  wizard.show(1);
  assert.equal(elements.get('#import-power-col').textContent, 'Source');
  assert.equal(elements.get('#import-pick-vms').innerHTML, '');
});
