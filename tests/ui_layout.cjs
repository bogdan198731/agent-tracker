// Layout and hierarchy contracts for the dashboard: what needs a human is surfaced
// first, terminal states stay compact, paid and destructive actions are deliberate,
// and a stuck ticket explains itself before asking for a decision.
const assert = require('node:assert/strict');
const { test } = require('node:test');
const { page, memoryStorage } = require('./ui_harness.cjs');

const tk = (id, state, extra = {}) => ({id, title: `${id} title`, state, ...extra});

const board = (extra = {}) => ({
  tickets: [
    tk('T-DRAFT', 'draft'), tk('T-RUN', 'in_progress', {assignee: 'codex'}),
    tk('T-ESC', 'escalated', {assignee: 'claude'}), tk('T-BLK', 'blocked', {issue: 'jsdom is missing'}),
    tk('T-STOP', 'escalated', {stopped: true}),
    tk('T-DONE-1', 'done'), tk('T-DONE-2', 'done'), tk('T-DONE-3', 'done'), tk('T-GONE', 'abandoned'),
  ],
  human_queue: [{id: 'T-ESC', title: 'T-ESC title', note: 'recovery agent could not resolve the problem safely'},
                {id: 'T-STOP', title: 'T-STOP title', note: 'stopped by human'}],
  events: [], agents: [], epics: [], building: [], counts: {events: 0}, spend_total: 12,
  ...extra,
});

test('escalated and blocked tickets lead the page with their reason', () => {
  const p = page();
  p.ctx.render(board());
  const attention = p.html('#attention');
  assert.match(attention, /Needs your decision/);
  assert.match(attention, /T-ESC[\s\S]*recovery agent could not resolve the problem safely/);
  assert.match(attention, /T-STOP[\s\S]*Stopped by a human/);
  assert.match(attention, /resolve as human/);
  assert.match(attention, /Recovering[\s\S]*T-BLK[\s\S]*jsdom is missing/);
  const columns = p.html('#board');
  for (const id of ['T-ESC', 'T-BLK', 'T-STOP']) assert.doesNotMatch(columns, new RegExp(id));
  assert.match(columns, /T-RUN/);
});

test('a quiet board has no attention strip', () => {
  const p = page();
  p.ctx.render(board({tickets: [tk('T-RUN', 'in_progress')], human_queue: []}));
  assert.equal(p.html('#attention'), '');
});

test('stats lead with what needs a human', () => {
  const p = page();
  p.ctx.render(board());
  const stats = p.html('#stats');
  assert.match(stats, /class="stat alert orange"[^]*?>2<[^]*?needs you/);
  assert.match(stats, /class="stat alert red"[^]*?>1<[^]*?recovering/);
  assert.match(stats, /\$4\.00 per shipped/);
  assert.doesNotMatch(stats, /events/);
});

test('done and abandoned start collapsed to counts and expand on demand', () => {
  const storage = memoryStorage();
  const p = page({storage});
  p.ctx.render(board());
  let columns = p.html('#board');
  assert.match(columns, /class="col rail"[^]*?done[^]*?>3</);
  assert.doesNotMatch(columns, /T-DONE-1|T-GONE/);
  p.ctx.toggleCol('done');
  columns = p.html('#board');
  assert.match(columns, /T-DONE-1/);
  assert.doesNotMatch(columns, /T-GONE/);
  // the choice survives a reload
  const reloaded = page({storage});
  reloaded.ctx.render(board());
  assert.match(reloaded.html('#board'), /T-DONE-1/);
});

test('cards carry no paid action; the ticket dialog does', () => {
  const p = page();
  p.ctx.render(board());
  assert.doesNotMatch(p.html('#board'), /buildLive|build live/i);
  const detail = state => ({ticket: {id: 'T-1', title: 't', state, spec: {goal: 'g'}, acceptance: [],
    budget: {}, execution: {}, links: {}}, events: [], spend: {cap: 1, total: 0, rows: []},
    transcripts: [], agents: [], building: false});
  p.ctx.renderDetail(detail('ready'), false);
  assert.match(p.html('#modal-body'), /buildLive\(/);
  p.ctx.renderDetail(detail('in_progress'), false);
  assert.match(p.html('#modal-body'), /stopTicket\(/);
  assert.doesNotMatch(p.html('#modal-body'), /buildLive\(/);
});

const escalatedDetail = () => ({
  ticket: {id: 'T-ESC', title: 'Migrate billing', state: 'escalated',
           spec: {goal: 'Move billing to v3'}, acceptance: [{kind: 'command', run: 'npm test'}],
           budget: {cost_usd_cap: 15, attempts: 3, tokens: 8000000},
           execution: {recovery_notes: 'npm test still fails: jsdom missing'}, links: {}},
  events: [{kind: 'ticket.state_changed', actor: 'agent:triage-1', t: '13:44:09',
            payload: {from: 'blocked', to: 'escalated', note: 'recovery agent could not resolve the problem safely'}}],
  spend: {cap: 15, total: 16.2, rows: []}, transcripts: [], agents: [], kb: [], building: false,
});

test('a stuck ticket explains itself, then asks for the decision, then shows the contract', () => {
  const p = page();
  p.ctx.renderDetail(escalatedDetail(), false);
  const body = p.html('#modal-body');
  const why = body.indexOf('recovery agent could not resolve the problem safely');
  const decide = body.indexOf('Save &amp; re-queue');
  const contract = body.indexOf('Contract');
  assert.ok(why > -1 && why < decide && decide < contract, 'order: reason, decision, contract');
  assert.match(body, /npm test still fails: jsdom missing/);
  assert.match(body, /class="danger quiet"[^>]*abandonTicket/);
  assert.match(body, /class="mstate" style="color:var\(--orange\)/);
});

test('an open retry circuit is explicit instead of looking like active recovery', () => {
  const p = page();
  const detail = escalatedDetail();
  detail.ticket.execution = {
    repeat_blocker: true,
    recovery_issue: 'The same PostgreSQL preflight failed after a worker retry',
  };
  detail.events[0].payload.note = 'the same blocker repeated; human or environment action required';
  p.ctx.renderDetail(detail, false);
  const body = p.html('#modal-body');
  assert.match(body, /Automatic retries stopped/);
  assert.match(body, /same blocker repeated/);
  assert.doesNotMatch(body, /Recovery in progress/);
});

test('a held draft and a waiting ready ticket say why', () => {
  const p = page();
  const base = escalatedDetail();
  p.ctx.renderDetail({...base, ticket: {...base.ticket, state: 'draft', execution: {}},
    events: [{kind: 'ticket.lint_failed', actor: 'system:spec-lint', t: '1',
              payload: {problems: ['acceptance is empty']}}]}, false);
  assert.match(p.html('#modal-body'), /Held in draft[\s\S]*acceptance is empty/);
  p.ctx.renderDetail({...base, ticket: {...base.ticket, state: 'ready', execution: {}},
    events: [{kind: 'ticket.dispatch_held', actor: 'system:dispatcher', t: '1',
              payload: {reason: 'conflicts with T-9 on search.py'}}]}, false);
  assert.match(p.html('#modal-body'), /Waiting to dispatch[\s\S]*conflicts with T-9 on search\.py/);
});

test('the header status chip, not the Run button, says what is running', () => {
  const p = page();
  p.ctx.render(board({running: true, running_label: 'building T-RUN, T-2', building: ['T-RUN', 'T-2']}));
  assert.equal(p.node('#status-text').textContent, 'building T-RUN, T-2');
  assert.equal(p.node('#btn-run').textContent, 'Running…');
  p.ctx.render(board({running: false, running_label: '', building: []}));
  assert.equal(p.node('#status-text').textContent, 'idle');
  assert.equal(p.node('#btn-run').textContent, 'Run');
});

test('load demo and reset both confirm before wiping the board', async () => {
  for (const button of ['#btn-demo', '#btn-reset']) {
    const p = page();
    const calls = [];
    p.ctx.fetch = async url => { calls.push(url); return {json: async () => ({})}; };
    p.ctx.confirm = () => false;
    await p.node(button).onclick();
    assert.deepEqual(calls, [], `${button} wiped the board without confirmation`);
    p.ctx.confirm = () => true;
    await p.node(button).onclick();
    assert.ok(calls.some(url => /\/api\/(demo|reset)/.test(url)), `${button} did nothing after confirming`);
  }
});

test('archive asks for a name, keeps the board on cancel, and explains a refusal', async () => {
  const p = page();
  const posts = [];
  p.ctx.fetch = async (url, init) => {
    if (init && init.method === 'POST') posts.push({url, body: JSON.parse(init.body)});
    return {json: async () => (url === '/api/archive' ? {ok: false, error: 'builds of UI-2 is in progress'}
                                                      : {ok: true, archives: []})};
  };
  const alerts = [];
  p.ctx.alert = message => alerts.push(message);
  p.ctx.prompt = () => null;
  await p.node('#btn-archive').onclick();
  assert.deepEqual(posts, [], 'archive ran without a name');
  p.ctx.prompt = () => 'Pokemon sprint 1';
  await p.node('#btn-archive').onclick();
  assert.deepEqual(posts, [{url: '/api/archive', body: {name: 'Pokemon sprint 1'}}]);
  assert.match(alerts[0], /in progress/);
});

test('the archived boards list escapes every value', () => {
  const p = page();
  const EVIL = '<img src=x onerror=alert(1)>';
  const html = p.ctx.renderArchives([{id: 1, name: EVIL, archived_at: EVIL, summary: {
    tickets: EVIL, events: 2, spend_usd: EVIL, states: {[EVIL]: 1}, epics: [{title: EVIL}],
    sandbox_tags: [{tag: EVIL}], problems: [EVIL]}}]);
  assert.ok(!html.includes('<img'), html);
  assert.match(html, /Download JSON/);
  assert.match(p.ctx.renderArchives([]), /No archived boards yet/);
});

test('a failed calibration reads as untrusted, not as a healthy agent', () => {
  const p = page();
  p.ctx.render(board({agents: [{id: 'gpt-builder', model: 'gpt-4o', rep: '1.00',
    cal: {status: 'done', passed: false}}]}));
  const agents = p.html('#agents');
  assert.match(agents, /class="agent-row untrusted"/);
  assert.match(agents, /calibration failed/);
});
