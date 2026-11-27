// Environment health is visible and human-gated start requests use only the repo contract.
const assert = require('node:assert/strict');
const { test } = require('node:test');
const { page } = require('./ui_harness.cjs');

const state = {
  tickets: [], events: [], epics: [], building: [], counts: {events: 0},
  spend_total: 0, human_queue: [], agents: [], health: {},
  environments: [{
    repo: 'C:\\work\\recipe-app', configured: true, healthy: false,
    services: [
      {id: 'database', healthy: false, required: true, code: 'service_unavailable',
       detail: 'connection refused'},
      {id: 'preview', healthy: true, required: true, detail: 'http 200'},
    ],
  }],
};

test('environment panel shows health, failure ownership and approved start action', () => {
  const p = page();
  p.ctx.render(state);
  const html = p.html('#environment');
  assert.match(html, /recipe-app/);
  assert.match(html, /database[\s\S]*service_unavailable/);
  assert.match(html, /preview[\s\S]*ready/);
  assert.match(html, /Start approved services/);
});

test('starting services requires confirmation and posts the exact board repo', async () => {
  const calls = [];
  const p = page({fetch: async (url, init = {}) => {
    calls.push({url, body: init.body && JSON.parse(init.body)});
    return {json: async () => ({ok: true})};
  }});
  calls.length = 0; // discard the dashboard's initial state poll
  p.ctx.confirm = () => false;
  await p.ctx.startEnvironment('C:\\work\\recipe-app');
  assert.equal(calls.length, 0);
  p.ctx.confirm = () => true;
  await p.ctx.startEnvironment('C:\\work\\recipe-app');
  assert.deepEqual(calls[0], {
    url: '/api/environment/start', body: {repo: 'C:\\work\\recipe-app'},
  });
});
