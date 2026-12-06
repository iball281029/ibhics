const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const app = fs.readFileSync('ibhics/manager/static/app.js', 'utf8');
const source = app.slice(app.indexOf('const replicationPhases ='), app.indexOf('let replicationView ='));
const context = vm.createContext({Date});
vm.runInContext(source, context);
test('phase steps show completed, current and upcoming phases', () => {
  const j = {operation:'sync', phase:'changes', phase_started:new Date(Date.now()-12000).toISOString()};
  const html = context.replicationPhaseSteps(j);
  assert.match(html, /✓ Preparing CBT/);
  assert.match(html, /✓ Creating snapshot/);
  assert.match(html, /<strong>Finding changed areas<\/strong>/);
  assert.match(html, /class="hint">Copying/);
  assert.match(context.replicationLive(j), /Finding changed areas · 12s/);
});
test('zero change enters cleanup and finished card shows latest timings', () => {
  assert.match(context.replicationLive({operation:'sync', phase:'cleanup', total_bytes:0}), /Cleaning up \/ saving point/);
  assert.match(context.replicationPhaseSummary({phase_durations:{prepare:12,snapshot:4,changes:3,copy:40}}), /Last run: prepare 12s · snapshot 4s · changes 3s · copy 40s/);
});
test('old agents keep the previous text and omit phase steps', () => {
  const job = {operation:'sync', total_bytes:0};
  assert.equal(context.replicationPhaseSteps(job), '');
  assert.equal(context.replicationPhaseSummary(job), '');
  assert.match(context.replicationLive(job), /Syncing · preparing the source snapshot/);
});
