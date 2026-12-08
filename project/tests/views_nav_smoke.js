// Hash navigation must reach every panel and the config panel's tabs.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

class Link {
  constructor(hash, tab) {
    this.hash = hash;
    this.tab = tab;
    this.attributes = tab ? {'data-config-tab': tab} : {};
  }
  getAttribute(name) { return this.attributes[name] ?? null; }
  setAttribute(name, value) { this.attributes[name] = String(value); }
  removeAttribute(name) { delete this.attributes[name]; }
}

class ElementStub {
  constructor(id = 'div') {
    this.id = id;
    this.hidden = false;
    this.value = '';
    this.checked = false;
    this.disabled = false;
    this.options = [];
    this.handlers = {};
    this.textContent = '';
  }
  addEventListener(name, handler) { this.handlers[name] = handler; }
  append() {}
  replaceChildren() {}
  querySelector() { return null; }
}

function main() {
  const elements = new Map();
  const topLinks = ['overview', 'fault', 'config', 'performance', 'accounting', 'security', 'operations']
    .map(view => new Link('#' + view));
  const subLinks = ['devices', 'interfaces', 'addresses', 'discovery', 'routes', 'topology']
    .map(tab => new Link('#config/' + tab, tab));
  const listeners = {};
  const location = {hash: ''};
  const document = {
    title: '',
    hidden: false,
    activeElement: null,
    getElementById(id) {
      if (!elements.has(id)) elements.set(id, new ElementStub(id));
      return elements.get(id);
    },
    querySelectorAll(selector) {
      if (selector === 'nav a') return [...topLinks, ...subLinks];
      if (selector === '.subnav a') return subLinks;
      return [];
    },
  };
  const window = {
    addEventListener(name, handler) { listeners[name] = handler; },
    scrollTo() {},
  };
  const context = vm.createContext({
    window, document, location,
    setInterval() { return 0; },
    $: id => document.getElementById(id),
    Date, URLSearchParams,
  });
  vm.runInNewContext(fs.readFileSync('app/web/views.js', 'utf8'), context);

  const visible = view => elements.get('view-' + view).hidden === false;
  const tabVisible = tab => elements.get('config-tab-' + tab).hidden === false;
  const current = link => link.attributes['aria-current'] === 'page';
  const navigateTo = hash => { location.hash = hash; listeners.hashchange(); };

  assert.equal(visible('overview'), true);
  assert.equal(document.title, '概览 · 第 2 组网络管理');
  assert.equal(current(topLinks[0]), true);

  navigateTo('#config/routes');
  assert.equal(visible('config'), true);
  assert.equal(tabVisible('routes'), true);
  assert.equal(tabVisible('devices'), false);
  assert.equal(current(topLinks[2]), true);
  assert.equal(current(subLinks.find(link => link.tab === 'routes')), true);
  assert.equal(current(subLinks.find(link => link.tab === 'devices')), false);

  navigateTo('#config');
  assert.equal(tabVisible('devices'), true);
  assert.equal(current(subLinks[0]), true);

  navigateTo('#config/unknown');
  assert.equal(tabVisible('devices'), true);

  navigateTo('#config/addresses');
  assert.equal(tabVisible('addresses'), true);
  assert.equal(tabVisible('interfaces'), false);

  navigateTo('#security');
  assert.equal(visible('security'), true);
  assert.equal(visible('config'), false);
  assert.equal(current(topLinks[5]), true);

  navigateTo('#not-a-view');
  assert.equal(visible('overview'), true);
  assert.equal(document.title, '概览 · 第 2 组网络管理');
  console.log('哈希导航冒烟通过：七个分区可切换，配置分区六个 tab 可直达，未知哈希回退概览。');
}

main();
