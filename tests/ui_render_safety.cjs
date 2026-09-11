// Rendering safety for the dashboard: the real ui/index.html script runs against a
// stub DOM, and every rendered region is checked for injection, double escaping,
// ambiguous state colors, and needless DOM rewrites on identical polls.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { test } = require('node:test');
const vm = require('node:vm');

const html = fs.readFileSync(path.join(__dirname, '../ui/index.html'), 'utf8');
const css = html.match(/<style>([\s\S]*?)<\/style>/)[1];
const script = html.match(/<script>([\s\S]*?)<\/script>/)[1];

function page() {
  const nodes = new Map();
  const writes = {};
  const el = sel => {
    if (!nodes.has(sel)) {
      let inner = '';
      nodes.set(sel, {
        get innerHTML() { return inner; },
        set innerHTML(v) { inner = v; writes[sel] = (writes[sel] || 0) + 1; },
        textContent: '', value: '', checked: false, disabled: false, title: '',
        style: {}, scrollTop: 0, scrollLeft: 0, options: [],
        classList: {add() {}, remove() {}, contains() { return false; }},
        appendChild() {}, contains() { return false; }, addEventListener() {},
      });
    }
    return nodes.get(sel);
  };
  const document = {
    querySelector: el, getElementById: id => el('#' + id), querySelectorAll: () => [],
    addEventListener() {}, createElement: () => ({}), activeElement: null, title: '',
  };
  const ctx = {document, console, setInterval() {}, fetch: () => new Promise(() => {})};
  ctx.window = ctx;
  vm.createContext(ctx);
  vm.runInContext(script, ctx);
  const rendered = () => [...nodes.values()].map(n => n.innerHTML).join('\n');
  return {ctx, writes, rendered, html: sel => el(sel).innerHTML};
}

// A tag, an attribute breakout, and a JS-string breakout in one value.
const EVIL = `x"' data-pwn="1"><b class="probe">');globalThis.pwned=1;('`;

const HANDLERS = ['openTicket', 'openEpic', 'buildEpic', 'buildLive', 'resolve', 'calAgent',
  'delAgent', 'saveTicket', 'abandonTicket', 'stopTicket', 'closeTicket'];

function assertSafe(markup) {
  assert.ok(!markup.includes('<b class="probe">'), 'raw markup from data reached the DOM');
  assert.ok(!markup.includes('data-pwn="1"'), 'data broke out of an attribute');
  const decode = s => s.replace(/&quot;/g, '"').replace(/&#39;/g, "'").replace(/&lt;/g, '<')
    .replace(/&gt;/g, '>').replace(/&amp;/g, '&');
  // Browsers entity-decode handler attributes BEFORE running them, so entity
  // escaping alone does not protect a JS string there. Execute each one.
  for (const [, code] of markup.matchAll(/onclick="([^"]*)"/g)) {
    const sandbox = {pwned: undefined, calls: []};
    for (const name of HANDLERS) sandbox[name] = (...args) => sandbox.calls.push(args);
    vm.createContext(sandbox);
    vm.runInContext(`(function(event){ ${decode(code)} })({stopPropagation(){}})`, sandbox);
    assert.equal(sandbox.pwned, undefined, `handler ran injected code: ${code}`);
    for (const args of sandbox.calls)
      for (const arg of args) assert.ok(['string', 'boolean'].includes(typeof arg), code);
  }
}

const hostileState = () => ({
  tickets: [
    {id: EVIL, title: EVIL, state: 'escalated', assignee: EVIL, attempt: EVIL,
     difficulty: EVIL, parent_id: EVIL},
    {id: EVIL, title: EVIL, state: 'draft', pinned: EVIL},
  ],
  events: [
    {seq: 4, ticket_id: EVIL, kind: 'ticket.state_changed', payload: {from: EVIL, to: EVIL}, actor: EVIL, t: EVIL},
    {seq: 3, ticket_id: 'T-1', kind: 'bid.awarded', payload: {winner: EVIL, bid: EVIL}, actor: 'a', t: '1'},
    {seq: 2, ticket_id: 'T-1', kind: 'provider.failover',
     payload: {role: EVIL, from: {provider: EVIL}, to: {provider: EVIL}}, actor: 'a', t: '1'},
    {seq: 1, ticket_id: 'T-1', kind: EVIL, payload: {}, actor: 'a', t: '1'},
  ],
  agents: [
    {id: EVIL, model: EVIL, rep: '1', base: EVIL, true_cost: {easy: EVIL, medium: 1, hard: 1},
     cal: {status: 'error', error: EVIL}},
    {id: 'codex', model: 'codex', rep: '1', cal: {}},
  ],
  health: {codex: {ok: false, error: EVIL, version: EVIL}},
  human_queue: [{id: EVIL, title: EVIL}],
  epics: [{id: EVIL, title: EVIL, goal: EVIL, total: 2, done: 1, open: 1}],
  building: [], counts: {events: 4}, spend_total: 0,
});

const detail = (overrides = {}) => ({
  ticket: {id: EVIL, title: EVIL, state: 'escalated', parent_id: EVIL,
           spec: {goal: EVIL, files: [EVIL], non_goals: [EVIL], repo: EVIL, agent: EVIL,
                  difficulty: 'hard', decisions: [{q: EVIL, a: EVIL}]},
           acceptance: [{kind: 'command', run: EVIL}, {kind: EVIL}],
           budget: {cost_usd_cap: 15, attempts: 3, tokens: 8000000},
           execution: {assignee: EVIL, model: EVIL, attempt: 2}, links: {blocked_by: [EVIL]}},
  events: [
    {kind: 'ticket.state_changed', actor: EVIL, t: EVIL,
     payload: {from: 'verifying', to: 'in_progress',
               note: 'npm test -> 3 failing: expected <Leaderboard/> & got null'}},
    {kind: 'bid.awarded', actor: 'system:auctioneer', t: '1', payload: {winner: 'a&b', bid: 0.9}},
  ],
  kb: [{id: EVIL}],
  spend: {cap: 15, total: 1, rows: [{attempt: EVIL, role: EVIL, usd: 1, tokens: EVIL}]},
  transcripts: [{attempt: EVIL, role: EVIL, text: EVIL}],
  agents: [EVIL],
  building: false,
  ...overrides,
});

test('board, feed, agents, queue and epics escape every data value', () => {
  const p = page();
  p.ctx.render(hostileState());
  assertSafe(p.rendered());
});

test('cost analytics escape agent names and ticket ids', () => {
  const p = page();
  p.ctx.renderCosts({totals: {usd: 2, done: 1, escalated: 1, per_shipped: 2},
    by_role: [{role: EVIL, usd: 1}, {role: 'builder', usd: 1}],
    agents: [{agent: EVIL, usd: 1, shipped: 1, worked: 1, per_shipped: 1}],
    top_tickets: [{id: EVIL, state: EVIL, usd: 1, attempts: 1}]});
  assertSafe(p.html('#costs'));
});

test('ticket detail and the human gate escape every data value', () => {
  const p = page();
  p.ctx.renderDetail(detail(), false);
  assertSafe(p.html('#modal-body'));
  p.ctx.renderDetail(detail({ticket: {...detail().ticket, state: 'in_progress'}}), false);
  assertSafe(p.html('#modal-body'));
});

test('epic graph escapes child ids and titles', () => {
  const p = page();
  p.ctx.renderEpicGraph({epic: {id: EVIL, goal: EVIL, decisions: [{q: EVIL, a: EVIL}]},
    children: [{id: EVIL, title: EVIL, state: 'ready', blocked_by: [], files: [EVIL], goal: EVIL,
                assignee: EVIL}], building: []});
  assertSafe(p.html('#modal-body'));
});

test('timeline notes are escaped exactly once', () => {
  const p = page();
  p.ctx.renderDetail(detail(), false);
  const body = p.html('#modal-body');
  assert.ok(body.includes('npm test -&gt; 3 failing: expected &lt;Leaderboard/&gt; &amp; got null'), body);
  assert.ok(body.includes('a&amp;b'));
  assert.ok(!/&amp;(gt|lt|amp|quot|#39);/.test(body), 'double-escaped entity rendered as text');
});

test('every ticket state has its own color', () => {
  const p = page();
  const colors = vm.runInContext('STATES.concat(ATTN).map(s => s[1])', p.ctx);
  assert.equal(new Set(colors).size, colors.length, `shared state colors: ${colors}`);
});

test('only an exhausted budget is styled as an alarm', () => {
  const p = page();
  const state = hostileState();
  state.events = [
    {seq: 2, ticket_id: 'T-1', kind: 'budget.tick', payload: {}, actor: 'a', t: '1'},
    {seq: 1, ticket_id: 'T-2', kind: 'budget.exhausted', payload: {}, actor: 'a', t: '1'},
  ];
  p.ctx.render(state);
  const feed = p.html('#feed');
  assert.match(feed, /class="k b">budget\.exhausted/);
  assert.doesNotMatch(feed, /class="k b">budget\.tick/);
});

test('recovery spend has its own color in the cost split', () => {
  const p = page();
  p.ctx.renderCosts({totals: {usd: 3, done: 1, escalated: 0, per_shipped: 3},
    by_role: [{role: 'builder', usd: 1}, {role: 'recovery', usd: 1}, {role: 'reviewer', usd: 1}],
    agents: [], top_tickets: []});
  assert.doesNotMatch(p.html('#costs'), /var\(--gray\)/);
});

test('identical polls leave the DOM alone, so text selections survive', () => {
  const p = page();
  const state = hostileState();
  p.ctx.render(state);
  p.ctx.render(state);                 // new events lose their "fresh" flash here
  const settled = {...p.writes};
  p.ctx.render(state);
  assert.deepEqual(p.writes, settled);
  p.ctx.renderDetail(detail(), false);
  const opened = p.writes['#modal-body'];
  p.ctx.renderDetail(detail(), true);
  assert.equal(p.writes['#modal-body'], opened, 'poll refresh rewrote an unchanged ticket');
  p.ctx.renderDetail(detail(), false);
  assert.equal(p.writes['#modal-body'], opened + 1, 'opening a ticket must always render it');
});

test('monospace token is defined and card badges do not inherit panel rows', () => {
  const root = css.match(/:root\s*\{([^}]*)\}/)[1];
  assert.match(root, /--font-mono\s*:/);
  assert.doesNotMatch(css, /(^|[\s,}])\.agent(?![\w-])/m,
    'a bare .agent selector also matches the agent badges on ticket cards');
});
