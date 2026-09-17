// Runs the real ui/index.html script against a stub DOM so rendering can be tested
// in Node without a browser. Every element is a permissive stub that records
// innerHTML writes; selectors map to one stable stub each.
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const html = fs.readFileSync(path.join(__dirname, '../ui/index.html'), 'utf8');
const css = html.match(/<style>([\s\S]*?)<\/style>/)[1];
const script = html.match(/<script>([\s\S]*?)<\/script>/)[1];

function page({storage, timers, fetch, hash = ''} = {}) {
  const nodes = new Map();
  const writes = {};
  const node = sel => {
    if (!nodes.has(sel)) {
      let inner = '';
      const attrs = {};
      nodes.set(sel, {
        get innerHTML() { return inner; },
        set innerHTML(v) { inner = v; writes[sel] = (writes[sel] || 0) + 1; },
        textContent: '', value: '', checked: false, disabled: false, title: '', hidden: false,
        open: false, style: {}, scrollTop: 0, scrollLeft: 0, options: [],
        classList: {add() {}, remove() {}, contains() { return false; }, toggle() {}},
        setAttribute(k, v) { attrs[k] = String(v); }, getAttribute: k => attrs[k] ?? null,
        removeAttribute(k) { delete attrs[k]; },
        appendChild() {}, contains() { return false; }, addEventListener() {}, focus() {},
        scrollIntoView() {},
      });
    }
    return nodes.get(sel);
  };
  const document = {
    querySelector: node, getElementById: id => node('#' + id), querySelectorAll: () => [],
    addEventListener() {}, createElement: () => ({}), activeElement: null, title: '',
  };
  const ctx = {document, console, AbortController, fetch: fetch || (() => new Promise(() => {})),
               location: {hash}, addEventListener() {},
               setInterval() {}, setTimeout() {}, clearTimeout() {}, ...timers};
  if (storage) ctx.localStorage = storage;
  ctx.window = ctx;
  vm.createContext(ctx);
  vm.runInContext(script, ctx);
  const rendered = () => [...nodes.values()].map(n => n.innerHTML).join('\n');
  return {ctx, writes, node, rendered, html: sel => node(sel).innerHTML};
}

function memoryStorage() {
  const data = {};
  return {getItem: k => (k in data ? data[k] : null), setItem: (k, v) => { data[k] = String(v); }, data};
}

module.exports = {html, css, script, page, memoryStorage};
