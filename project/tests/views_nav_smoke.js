// Exercise the real hash router against the links and targets in the shipped page.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const routes = {
  overview: [],
  fault: ['current', 'reliability', 'observations', 'history', 'diagnostics', 'ping', 'replay'],
  config: ['devices', 'interfaces', 'addresses', 'discovery', 'routes', 'topology', 'snapshots'],
  performance: ['latency', 'rates', 'iperf', 'history'],
  accounting: ['interfaces', 'matrix', 'pairs', 'analysis', 'bills'],
  security: ['risks', 'scans', 'baselines', 'checks', 'changes', 'rules'],
  operations: ['collect', 'remediation', 'runs', 'limits', 'health'],
};
const read = file => fs.readFileSync(path.join(__dirname, '../app/web', file), 'utf8');
const html = read('index.html');

class ElementStub {
  constructor(tag, content = '') {
    this.attributes = Object.fromEntries(Array.from(tag.matchAll(/\s([\w-]+)="([^"]*)"/g), m => [m[1], m[2]]));
    this.id = this.attributes.id;
    this.hash = this.attributes.href;
    this.hidden = /\shidden\b/.test(tag);
    this.textContent = content.replace(/<[^>]+>/g, '').trim();
    this.value = '';
    this.handlers = {};
  }
  getAttribute(name) { return this.attributes[name] ?? null; }
  setAttribute(name, value) { this.attributes[name] = String(value); }
  removeAttribute(name) { delete this.attributes[name]; }
  addEventListener(name, handler) { this.handlers[name] = handler; }
}

// Deliberately don't manufacture missing DOM nodes. Broken aria-controls, a
// duplicate target or a link in the wrong panel should fail before navigation.
const elements = new Map();
const primary = [], secondary = [];
let panel = '';
for (const [tag, body] of html.matchAll(/<nav\b[^>]*>([\s\S]*?)<\/nav>|<[\w-]+\b[^>]*\sid="[^"]+"[^>]*>/g)) {
  if (body !== undefined) {
    if (panel) assert.match(tag, /^<nav\b[^>]*\bclass="[^"]*\bsubnav\b/, panel);
    const links = panel ? secondary : primary;
    for (const [, anchor, text] of body.matchAll(/(<a\b[^>]*>)([\s\S]*?)<\/a>/g)) {
      const link = new ElementStub(anchor, text);
      if (panel) assert.ok(link.hash.startsWith('#' + panel + '/'), link.hash);
      links.push(link);
    }
  } else {
    const element = new ElementStub(tag);
    if (tag.startsWith('<section ') && element.id.startsWith('view-')) panel = element.id.slice(5);
    element.panel = panel;
    assert.ok(!elements.has(element.id), 'Duplicate ID: ' + element.id);
    elements.set(element.id, element);
  }
}
const get = id => elements.get(id);
const target = link => get(link.getAttribute('aria-controls'));
const hashes = links => links.map(link => link.hash);
assert.deepEqual(hashes(primary), Object.keys(routes).map(view => '#' + view));
const expected = Object.entries(routes).flatMap(([view, tabs]) => tabs.map(tab => '#' + view + '/' + tab));
assert.deepEqual(hashes(secondary), expected);
const validLinks = new Set(hashes([...primary, ...secondary]));
for (const [, hash] of html.matchAll(/\shref="(#[^"]+)"/g)) {
  assert.ok(validLinks.has(hash), 'Unknown shortcut: ' + hash);
}
for (const link of secondary) {
  const [view, tab] = link.hash.slice(1).split('/');
  assert.ok(link.textContent, 'Missing label: ' + link.hash);
  assert.equal(target(link)?.id, view + '-tab-' + tab, link.hash);
  assert.equal(target(link).panel, view, link.hash);
}

const listeners = {};
const location = {hash: '#security/scans'};
const document = {
  title: '',
  getElementById: get,
  querySelectorAll(selector) {
    if (selector === '.app-bar nav a') return primary;
    if (selector === '.subnav a') return secondary;
    throw new Error('Unexpected selector: ' + selector);
  },
};
const window = {
  addEventListener(name, handler) { listeners[name] = handler; },
  scrollTo() {},
};
vm.runInNewContext(read('views.js'), {window, document, location, $:get, setInterval() {}, URLSearchParams});

const current = links => hashes(links.filter(link => link.getAttribute('aria-current') === 'page'));
function check(view, tab) {
  const active = '#' + view;
  const child = tab && active + '/' + tab;
  assert.deepEqual(current(primary), [active], location.hash);
  assert.deepEqual(current(secondary), tab ? [child] : [], location.hash);
  assert.deepEqual(Object.keys(routes).filter(id => !get('view-' + id).hidden), [view], location.hash);
  const visible = secondary.filter(link => !target(link).hidden);
  assert.deepEqual(hashes(visible), tab ? [child] : [], location.hash);
  if (tab) assert.equal(document.title, [visible[0].textContent, get('page-title').textContent, '第 2 组网络管理'].join(' · '));
  else assert.equal(document.title, '概览 · 第 2 组网络管理');
  if (view === 'accounting') {
    for (const id of ['traffic-interface', 'traffic-direction']) {
      assert.equal(get(id + '-field').hidden, tab === 'pairs', location.hash);
      assert.equal(get(id).disabled, tab === 'pairs', location.hash);
    }
  }
  if (view === 'operations') assert.equal(get('admin-access').hidden, ['runs', 'health'].includes(tab), location.hash);
}
function visit(hash, view, tab) {
  location.hash = hash;
  listeners.hashchange();
  check(view, tab);
}

// A direct link must work before the first hashchange.
check('security', 'scans');
visit('', 'overview');
const drafts = {'admin-token':'fixture-only', 'baseline-note':'unsaved', 'fault-device':'host-2',
                'traffic-interface':'r-0-1:2', 'traffic-direction':'out',
                'risk-filter-state':'open', 'traffic-from':'2026-12-19T08:00:00'};
for (const [id, value] of Object.entries(drafts)) get(id).value = value;
for (const [view, tabs] of Object.entries(routes)) {
  for (const tab of tabs) visit('#' + view + '/' + tab, view, tab);
  visit('#' + view + '/unknown', view, tabs[0]);
  if (tabs.length) visit('#' + view + '/' + tabs.at(-1), view, tabs.at(-1));
  visit('#' + view, view, tabs[0]);
}
visit('#not-a-view', 'overview');
visit('#security/limits', 'security', 'risks');
for (const [id, value] of Object.entries(drafts)) assert.equal(get(id).value, value, id);
console.log('导航检查通过，覆盖 7 个一级页面、' + secondary.length + ' 个子页、直达链接、异常地址回退和输入保留。');
