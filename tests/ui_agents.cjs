// The agents admin screen: a separate view (#/agents) that lists the roster,
// shows each agent's type and hooks, and sends the admin's changes to the API.
const assert = require('node:assert/strict');
const { test } = require('node:test');
const { page } = require('./ui_harness.cjs');

const catalog = {
  specialties: [
    {id: 'generalist', label: 'Generalist', description: 'Takes any ticket.'},
    {id: 'ui_designer', label: 'UI designer', description: 'Visual design and accessibility.'},
    {id: 'backend', label: 'Backend developer', description: 'APIs and data.'},
  ],
  hook_triggers: [
    {id: 'before_work', label: 'Before work', description: 'Runs like setup.'},
    {id: 'after_build', label: 'After each build', description: 'Must pass like acceptance.'},
  ],
};

const state = () => ({
  tickets: [], events: [], epics: [], building: [], counts: {events: 0}, spend_total: 0,
  human_queue: [], agent_catalog: catalog,
  agents: [
    {id: 'designer-1', model: 'claude-sonnet-5', rep: '0.90', cal: {status: 'done', passed: true},
     specialty: 'ui_designer',
     hooks: [{id: 'h1', when: 'before_work', run: 'npm ci', timeout: 300},
             {id: 'h2', when: 'after_build', run: 'npm run lint', timeout: 120}]},
    {id: 'api-1', model: 'codex', rep: '1.40', cal: {}, specialty: 'backend', hooks: []},
  ],
});

// Records the admin's write requests; background polls get the sample board.
const recorder = () => {
  const calls = [];
  const fetch = async (url, init = {}) => {
    if (url === '/api/state') return {json: async () => state()};
    if (url === '/api/analytics') return {json: async () => ({})};
    calls.push({url, body: init.body ? JSON.parse(init.body) : null});
    return {json: async () => ({ok: true, id: 'new-1', hook: {id: 'h9'}})};
  };
  return {calls, fetch};
};

test('the agents screen follows the URL', () => {
  const agents = page({hash: '#/agents'});
  assert.equal(agents.node('#agents-screen').hidden, false);
  assert.equal(agents.node('#board-screen').hidden, true);
  assert.equal(agents.node('#nav-agents').getAttribute('aria-current'), 'page');
  const board = page({hash: ''});
  assert.equal(board.node('#agents-screen').hidden, true);
  assert.equal(board.node('#board-screen').hidden, false);
  assert.equal(board.node('#nav-agents').getAttribute('aria-current'), null);
});

test('the roster lists every agent with its type, reputation and hooks', () => {
  const p = page({hash: '#/agents'});
  p.ctx.render(state());
  const roster = p.html('#agent-roster');
  assert.match(roster, /designer-1[\s\S]*UI designer[\s\S]*0\.90[\s\S]*2 hooks/);
  assert.match(roster, /api-1[\s\S]*Backend developer[\s\S]*no hooks/);
  assert.equal(p.node('#roster-count').textContent, '2 agents');
  assert.match(p.html('#ad-type'), /<option value="ui_designer">UI designer<\/option>/);
  assert.match(p.html('#hk-when'), /After each build/);
});

test('filtering by type narrows the roster', () => {
  const p = page({hash: '#/agents'});
  p.ctx.render(state());
  p.node('#ag-filter').value = 'backend';
  p.ctx.renderAgentsScreen();
  assert.doesNotMatch(p.html('#agent-roster'), /designer-1/);
  assert.match(p.html('#agent-roster'), /api-1/);
  assert.equal(p.node('#roster-count').textContent, '1 of 2 agents');
});

test('selecting an agent shows its type and its hooks grouped by trigger', () => {
  const p = page({hash: '#/agents'});
  p.ctx.render(state());
  p.ctx.selectAgent('designer-1');
  assert.match(p.html('#agent-detail'), /designer-1[\s\S]*claude-sonnet-5/);
  assert.equal(p.node('#ad-type').value, 'ui_designer');
  assert.match(p.html('#agent-hooks'), /Before work[\s\S]*npm ci[\s\S]*After each build[\s\S]*npm run lint[\s\S]*120s/);
  p.ctx.selectAgent('api-1');
  assert.equal(p.node('#ad-type').value, 'backend');
  assert.equal((p.html('#agent-hooks').match(/>none</g) || []).length, 2);
});

test('a result message does not follow the admin to another agent', async () => {
  const {fetch} = recorder();
  const p = page({hash: '#/agents', fetch});
  p.ctx.render(state());
  p.ctx.selectAgent('designer-1');
  await p.ctx.saveAgentType();
  assert.match(p.node('#ad-msg').textContent, /designer-1/);
  p.ctx.selectAgent('api-1');
  assert.equal(p.node('#ad-msg').textContent, '');
});

test('the board sidebar summarizes agents and links to the screen', () => {
  const p = page();
  p.ctx.render(state());
  const summary = p.html('#agents');
  assert.match(summary, /href="#\/agents"[^>]*>designer-1<[\s\S]*UI designer/);
  assert.doesNotMatch(summary, /delAgent|calAgent/, 'administration moved to the Agents screen');
});

test('registering an agent sends its type', async () => {
  const {calls, fetch} = recorder();
  const p = page({hash: '#/agents', fetch});
  p.ctx.render(state());
  Object.assign(p.node('#ag-id'), {value: 'designer-2'});
  Object.assign(p.node('#ag-model'), {value: 'claude-sonnet-5'});
  Object.assign(p.node('#ag-type'), {value: 'ui_designer'});
  await p.ctx.addAgent();
  const call = calls.find(c => c.url === '/api/agent');
  assert.equal(call.body.specialty, 'ui_designer');
  assert.equal(call.body.id, 'designer-2');
});

test('changing the type and adding a hook target the selected agent', async () => {
  const {calls, fetch} = recorder();
  const p = page({hash: '#/agents', fetch});
  p.ctx.render(state());
  p.ctx.selectAgent('api-1');
  p.node('#ad-type').value = 'qa';
  await p.ctx.saveAgentType();
  assert.deepEqual(calls.find(c => c.url === '/api/agent/update').body, {id: 'api-1', specialty: 'qa'});
  Object.assign(p.node('#hk-when'), {value: 'after_build'});
  Object.assign(p.node('#hk-run'), {value: 'pytest -q'});
  Object.assign(p.node('#hk-timeout'), {value: '600'});
  await p.ctx.addHook();
  assert.deepEqual(calls.find(c => c.url === '/api/agent/hook').body,
                   {agent: 'api-1', when: 'after_build', run: 'pytest -q', timeout: '600'});
  assert.equal(p.node('#hk-run').value, '', 'the command field clears after a successful add');
});

test('removing a hook or an agent asks first', async () => {
  const {calls, fetch} = recorder();
  const p = page({hash: '#/agents', fetch});
  p.ctx.render(state());
  let asked = '';
  p.ctx.confirm = message => { asked = message; return false; };
  await p.ctx.removeHook('designer-1', 'h2');
  await p.ctx.delAgent('designer-1');
  assert.deepEqual(calls, []);
  assert.match(asked, /Remove agent designer-1/);
  p.ctx.confirm = message => { asked = message; return true; };
  await p.ctx.removeHook('designer-1', 'h2');
  assert.match(asked, /npm run lint/, 'the confirmation names the hook being removed');
  assert.ok(calls.some(c => c.url === '/api/agent/hook/delete?agent=designer-1&hook=h2'));
});

test('a ticket shows which type built it and how many agent hooks gate it', () => {
  const p = page();
  p.ctx.render(state());
  p.ctx.renderDetail({
    ticket: {id: 'T-1', title: 't', state: 'in_progress', spec: {goal: 'g'}, acceptance: [], budget: {},
             links: {}, execution: {assignee: 'designer-1', specialty: 'ui_designer',
                                    hooks: [{id: 'h2', when: 'after_build', run: 'npm run lint'}]}},
    events: [], spend: {cap: 1, total: 0, rows: []}, transcripts: [], agents: ['designer-1'],
    agent_types: {'designer-1': 'UI designer'}, building: false}, false);
  assert.match(p.html('#modal-body'), /by designer-1 · UI designer[\s\S]*1 agent hook/);
});
