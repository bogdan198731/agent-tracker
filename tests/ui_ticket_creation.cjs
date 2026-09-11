const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { test } = require('node:test');
const vm = require('node:vm');

const html = fs.readFileSync(path.join(__dirname, '../ui/index.html'), 'utf8');
const script = html.match(/<script>([\s\S]*?)<\/script>/)[1];
new vm.Script(script);
const handler = name => script.match(new RegExp(`window\\.${name} = [\\s\\S]*?\\n\\};`))[0];
function deferred() {
  let resolve;
  const promise = new Promise(done => { resolve = done; });
  return {promise, resolve};
}

function form(preflight, questions = null) {
  const elements = Object.fromEntries([
    'nt-title', 'nt-goal', 'nt-files', 'nt-diff', 'nt-repo', 'nt-gitinit', 'nt-stack',
    'nt-irr', 'nt-msg', 'nt-qs', 'nt-create-btn',
  ].map(id => [id, {value: '', checked: false, textContent: '', innerHTML: ''}]));
  elements['nt-title'].value = 'Fix typo';
  elements['nt-goal'].value = 'Fix a typo in a Python comment';
  elements['nt-diff'].value = 'easy';
  const requests = [];
  const scope = {
    window: {}, document: {getElementById: id => elements[id]}, AbortController,
    ntQs: questions, ntBusy: false, ntGoalVersion: 0, ntInterview: null,
    renderQuestionSet: qs => { scope.rendered = qs; },
    collectQuestionAnswers: qs => (qs || []).map(q => ({q: q.q, a: 'Chosen direction', kind: q.kind})),
    tickPoll: () => {},
    fetch: async (url, init) => {
      const body = JSON.parse(init.body);
      requests.push({url, body});
      if (url === '/api/epic/questions') return {json: async () => Promise.race([
        preflight(), new Promise((_, reject) => {
          if(init.signal.aborted) reject(new Error('aborted'));
          else init.signal.addEventListener('abort', () => reject(new Error('aborted')), {once: true});
        }),
      ])};
      assert.equal(url, '/api/ticket');
      return {json: async () => ({ok: true, id: 'UI-1', ui_review_pending: body.ui_review_pending})};
    },
  };
  vm.createContext(scope);
  vm.runInContext(handler('resetNtQs') + '\n' + handler('createTask'), scope);
  scope.resetNtQs = scope.window.resetNtQs;
  return {scope, elements, requests, create: scope.window.createTask};
}

test('planner errors save a draft with an explicit pending decision', async () => {
  const f = form(() => ({ok: false, error: 'provider offline'}));
  await f.create();
  assert.deepEqual(f.requests.map(r => r.url), ['/api/epic/questions', '/api/ticket']);
  assert.equal(f.requests[1].body.ui_review_pending, true);
  assert.match(f.elements['nt-msg'].textContent, /UI review pending/);
  assert.equal(f.scope.ntQs, null);
});

test('network failures and invalid planner JSON still permit draft capture', async () => {
  for (const preflight of [() => {throw new TypeError('Failed to fetch');},
                           () => {throw new SyntaxError('Invalid JSON');}, () => ({ok: true})]) {
    const f = form(preflight);
    await f.create();
    assert.equal(f.requests[1].body.ui_review_pending, true);
  }
});

test('save for later makes no model call and retains the execution gate', async () => {
  const f = form(() => {throw new Error('must not invoke planner');});
  await f.create(true);
  assert.equal(f.requests.length, 1);
  assert.equal(f.requests[0].url, '/api/ticket');
  assert.equal(f.requests[0].body.ui_review_pending, true);
});

test('a successful non-UI interview can proceed directly', async () => {
  const f = form(() => ({ok: true, questions: []}));
  await f.create();
  assert.equal(f.requests[1].body.ui_review_pending, false);
  assert.deepEqual(f.requests[1].body.answers, []);
});

test('save for later can stop waiting for a slow planner', async () => {
  const f = form(() => new Promise(() => {}));
  const first = f.create();
  await Promise.resolve();
  await f.create(true);
  await first;
  assert.equal(f.requests.filter(r => r.url === '/api/ticket').length, 1);
  assert.equal(f.requests[1].body.ui_review_pending, true);
});

test('a successful UI interview waits for the human selection', async () => {
  const qs = [{q: 'Which UI?', kind: 'ui_template', options: [{id: 'a'}, {id: 'b'}]}];
  const f = form(() => ({ok: true, questions: qs}));
  await f.create();
  assert.equal(f.requests.length, 1);
  assert.equal(f.scope.rendered, qs);
  await f.create();
  assert.equal(f.requests.length, 2);
  assert.equal(f.requests[1].body.ui_review_pending, false);
  assert.equal(f.requests[1].body.answers[0].a, 'Chosen direction');
});

test('double clicking during planning creates only one ticket', async () => {
  const wait = deferred();
  const f = form(() => wait.promise);
  const first = f.create();
  await f.create();
  wait.resolve({ok: true, questions: []});
  await first;
  assert.equal(f.requests.filter(r => r.url === '/api/ticket').length, 1);
});

test('editing the goal during planning discards the stale result', async () => {
  const wait = deferred();
  const f = form(() => wait.promise);
  const first = f.create();
  f.elements['nt-goal'].value = 'A different goal';
  f.scope.window.resetNtQs();
  wait.resolve({ok: true, questions: []});
  await first;
  assert.equal(f.requests.filter(r => r.url === '/api/ticket').length, 0);
  assert.equal(f.scope.ntQs, null);
  assert.equal(f.scope.ntBusy, false);
});

test('a failed ticket save preserves the form and allows retry', async () => {
  const f = form(() => ({}), []);
  f.scope.fetch = async () => {throw new TypeError('server offline');};
  await f.create();
  assert.equal(f.elements['nt-goal'].value, 'Fix a typo in a Python comment');
  assert.equal(f.scope.ntBusy, false);
  assert.match(f.elements['nt-msg'].textContent, /could not save/);
});

test('saving a pending draft sends the manual UI decision', async () => {
  const values = {'ed-goal': 'Fix typo', 'ed-files': '', 'ed-diff': 'easy', 'ed-cap': '15',
    'ed-att': '3', 'ed-tok': '8', 'ed-agent': '', 'ed-ui-direction': 'No visual UI changes'};
  const elements = Object.fromEntries(Object.entries(values).map(([k, value]) => [k, {value}]));
  elements['ed-msg'] = {};
  let body;
  const scope = {window: {}, document: {getElementById: id => elements[id]}, tickPoll: () => {},
    fetch: async (_, init) => {
      body = JSON.parse(init.body);
      return {json: async () => ({ok: true, changed: ['ui_review_pending'], requeued: false})};
    }};
  vm.createContext(scope);
  vm.runInContext(handler('saveTicket'), scope);
  await scope.window.saveTicket('UI-1', false);
  assert.equal(body.ui_direction, 'No visual UI changes');
});
