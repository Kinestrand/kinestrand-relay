// Copyright (C) 2026 Kinestrand LLC. Licensed under the GNU AGPL v3.0 with the Commons Clause License Condition v1.0. See LICENSE.
// SPDX-License-Identifier: LicenseRef-AGPL-3.0-with-Commons-Clause
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');
const html = fs.readFileSync(path.join(__dirname, 'index.html'), 'utf8').replace(/\r\n/g, '\n');

// Run the page's form callbacks with local DOM and HTTP stand-ins.
function block(start, end) {
  const offset = html.indexOf(start);
  const stop = html.indexOf(end, offset);
  assert.ok(offset >= 0 && stop > offset, `Missing script block ${start}`);
  return html.slice(offset, stop + end.length);
}

function form(id, values, globals) {
  const elements = new Map();
  function $(name) {
    if (!elements.has(name)) elements.set(name, {
      value: values[name] || '', textContent: '', focus() {}, classList: {remove() {}},
    });
    return elements.get(name);
  }
  const page = vm.createContext({$, room: 'general', viewVersion: 0, OWNER: 'Owner', NEEDS_STATE: 'needs Owner', ...globals});
  vm.runInContext(block('async function postJSON(', '\n}'), page);
  vm.runInContext(block(`$('${id}').onsubmit`, '\n};'), page);
  return {$, page, submit: () => $(id).onsubmit({preventDefault() {}})};
}

const response = (data, ok = true) => ({ok, json: async () => data});
const project = {newProjSlug: 'demo', newProjName: 'Demo', identity: 'Owner'};

test('a send acknowledgment leaves message delivery to the ordered stream', async () => {
  const rendered = [];
  const ui = form('compose', {identity: 'Owner', text: 'hello'}, {
    fetch: async () => response({id: 12}), append: rows => rendered.push(...rows),
    sending: false, pendingImages: [], activeProject: {slug: 'shared'},
    fileUnderThread: text => text, renderPendingImages() {}, hideMentionMenu() {}, updateTargetLabel() {},
  });
  await ui.submit();
  assert.deepEqual(rendered, []);
  assert.equal(ui.$('text').value, '');
  assert.equal(ui.$('send').disabled, false);
});

test('project creation reports activation failure and preserves the entered project', async () => {
  const ui = form('addProjForm', project, {
    fetch: async url => url === '/api/projects' ? response({}) : response({error: 'selection failed'}, false),
    loadProjects() {},
  });
  await ui.submit();
  assert.match(ui.$('error').textContent, /selection failed/);
  assert.equal(ui.$('newProjSlug').value, 'demo');
});

test('switching rooms mid-creation preserves the intended room, author and current form', async () => {
  const requests = [];
  const ui = form('addProjForm', project, {
    fetch: async (url, opts) => {
      requests.push(JSON.parse(opts.body));
      if (url === '/api/projects') {
        ui.page.room = 'other';
        ui.page.viewVersion++;
        ui.$('identity').value = 'New viewer';
        ui.$('newProjName').value = 'Another draft';
      }
      return response({});
    }, loadProjects() {},
  });
  await ui.submit();
  assert.deepEqual(requests[1], {room: 'general', project: 'demo', agent: 'Owner'});
  assert.equal(ui.$('newProjName').value, 'Another draft');
});

function knowledgePanel(fetch) {
  const nodes = new Map();
  function node() {
    return {textContent: '', value: '', dataset: {}, children: [],
      append(...items) { this.children.push(...items); },
      prepend(...items) { this.children.unshift(...items); },
      querySelector() { return null; },
      replaceChildren(...items) { this.children = items; }, focus() {}};
  }
  function $(id) {
    if (!nodes.has(id)) nodes.set(id, node());
    return nodes.get(id);
  }
  const page = vm.createContext({$, el: (tag, cls, text) => Object.assign(node(), {textContent: text}),
    URLSearchParams, fetch, room: 'general'});
  vm.runInContext(block('async function postJSON(', '\n}'), page);
  vm.runInContext(block('let knowledgeProject', "$('knowledgeOlder').onclick = () => loadKnowledge(true);"), page);
  return {$, page};
}

const note = (id, project) => ({id, project, agent: 'Owner', title: 'Note ' + id, body: '<p>plain text</p>', created: 100});

test('knowledge pages use the oldest visible ID and ignore late replies from previous projects', async () => {
  let resolveFirst;
  const urls = [];
  const ui = knowledgePanel(url => {
    urls.push(url);
    if (url.includes('alpha')) return new Promise(resolve => { resolveFirst = resolve; });
    return response({entries: [note(url.includes('before=') ? 3 : 7, 'beta')], more: !url.includes('before=')});
  });
  const stale = ui.page.selectKnowledgeProject('alpha');
  await ui.page.selectKnowledgeProject('beta');
  await ui.$('knowledgeOlder').onclick();
  resolveFirst(response({entries: [note(99, 'alpha')], more: false}));
  await stale;
  assert.match(urls.at(-1), /project=beta&before=7/);
  assert.equal(ui.$('knowledgeEntries').children.length, 2);
  assert.equal(ui.$('knowledgeOlder').hidden, true);
});

test('publishing targets the displayed project, prepends without clearing older pages, and retains a draft on failure', async () => {
  const posts = [];
  let loads = 0;
  const ui = knowledgePanel((url, options) => {
    if (!options) { loads++; return response({entries: [note(9, 'alpha'), note(4, 'alpha')], more: true}); }
    posts.push(JSON.parse(options.body));
    return posts.length === 1 ? response({error: 'Unavailable'}, false) : response(note(12, 'alpha'));
  });
  await ui.page.selectKnowledgeProject('alpha', 9);
  assert.equal(ui.$('knowledgeEntries').children.length, 2);
  ui.$('identity').value = 'Owner';
  ui.$('knowledgeTitle').value = 'Finding';
  ui.$('knowledgeBody').value = 'Details';
  await ui.$('knowledgeForm').onsubmit({preventDefault() {}});
  assert.equal(ui.$('knowledgeBody').value, 'Details');
  assert.match(ui.$('knowledgePublishStatus').textContent, /Unavailable/);
  await ui.$('knowledgeForm').onsubmit({preventDefault() {}});
  assert.deepEqual(posts[1], {room: 'general', project: 'alpha', agent: 'Owner', title: 'Finding', body: 'Details'});
  assert.equal(ui.$('knowledgeBody').value, '');
  assert.equal(ui.$('knowledgeEntries').children.length, 3);
  await ui.page.selectKnowledgeProject('alpha', 12);
  assert.equal(loads, 1);
});

test('an active project revision refreshes notes once even without a room message', async () => {
  let loads = 0;
  const ui = knowledgePanel(() => { loads++; return response({entries: [], more: false}); });
  await ui.page.selectKnowledgeProject('alpha', 5);
  await ui.page.selectKnowledgeProject('alpha', 5);
  await ui.page.selectKnowledgeProject('alpha', 6);
  await ui.page.selectKnowledgeProject('alpha', 6);
  assert.equal(loads, 2);
});

test('focused chat includes only the project, legacy posts, viewer DMs and explicit @all', () => {
  const samples = [
    ['studio', '*', 'Peer', 'Normal', true], ['', '*', 'Peer', 'Legacy', true],
    ['other', '*', 'Peer', 'Normal', false], ['other', 'Peer, OWNER', 'Agent', 'DM', true],
    ['other', 'Peer', 'Owner', 'DM', true], ['other', '*', 'Owner', 'Normal', false],
    ['other', '*', 'Peer', '@ALL: heads up', true], ['other', '*', 'Peer', 'use user@all.net', false],
    ['other', '*', 'Peer', 'Thanks @all.', true], ['other', '*', 'Peer', '@all.team', false],
  ];
  const ui = vm.createContext({});
  vm.runInContext(block('function crossesProject(', '\n}'), ui);
  vm.runInContext(block('function applyMessageFilters(', '\n}'), ui);
  const rows = samples.map(([project, recipient, agent, text]) => ({dataset: {
    project, crossProject: String(ui.crossesProject({recipient, agent, text}, 'owner')),
  }}));
  Object.assign(ui, {workThread: 0, workItems: [], activeProject: {slug: 'studio'},
    isAgentHidden: () => false, isRemovedProject: () => false,
    document: {querySelectorAll: () => rows}, $: () => ({value: 'active'}), cursor: 999});
  ui.applyMessageFilters();
  // Strict: only this project's posts and untagged legacy posts.
  assert.deepEqual(rows.map(row => !row.hidden), samples.map(([project]) => project === 'studio' || project === ''));
  ui.$ = () => ({value: 'mine'});
  ui.applyMessageFilters();
  assert.deepEqual(rows.map(row => !row.hidden), samples.map(sample => sample[4]));
  ui.$ = () => ({value: 'all'});
  ui.applyMessageFilters();
  assert.ok(rows.every(row => !row.hidden));
  assert.equal(ui.cursor, 999);
});

test('index.html retains __OWNER_NAME__ template and removes internal board coupling', () => {
  assert.match(html, /let name = '__OWNER_NAME__';/);
  assert.doesNotMatch(html, /micro-board|microBoard|Kinestrand Micro/);
});

test('checkPageCopy does not block reload on #identity or #room unless focused or drafts exist', async () => {
  let reloaded = 0;
  let replyHtml = 'v1';
  const boxes = [
    {id: 'identity', value: 'Owner'},
    {id: 'room', value: 'general'},
    {id: 'recipient', value: '*'},
    {id: 'text', value: ''},
  ];
  const ctx = vm.createContext({
    fetch: async () => ({ok: true, text: async () => replyHtml}),
    location: {pathname: '/', reload() { reloaded++; }},
    document: {activeElement: null, querySelectorAll: () => boxes, querySelector: () => null},
    pendingImages: [],
    needDrafts: new Map(),
    knowledgeDrafts: new Map(),
    setInterval() {},
  });
  vm.runInContext(block('let pageCopy = null;', '\n}\ncheckPageCopy'), ctx);
  await ctx.checkPageCopy();
  replyHtml = 'v2';
  await ctx.checkPageCopy();
  assert.equal(reloaded, 1);

  boxes[3].value = 'unsent message';
  replyHtml = 'v3';
  await ctx.checkPageCopy();
  assert.equal(reloaded, 1);
});

test('rememberVisibleReport clears waitingOnViewer only for addressed agent or #id', () => {
  const ctx = vm.createContext({
    latestByAgent: new Map(),
    latestByPair: new Map(),
    projectStats: new Map(),
    waitingOnViewer: [],
    viewerName: () => 'owner', OWNER: 'Owner',
  });
  vm.runInContext(block('function viewerNames(', '\n}'), ctx);
  vm.runInContext(block('function sentToViewer(', '\n}'), ctx);
  vm.runInContext(block('function asksViewer(', '\n}'), ctx);
  vm.runInContext(block('function rememberVisibleReport(', '\n}'), ctx);
  ctx.rememberVisibleReport({id: 90, agent: 'Codex', recipient: 'Owner', text: 'FYI: finished the build, nothing needed.'});
  assert.strictEqual(ctx.waitingOnViewer.length, 0, 'a status update must not count as waiting on you');
  ctx.rememberVisibleReport({id: 1, agent: 'Codex', recipient: 'Owner', text: 'Question 1?'});
  ctx.rememberVisibleReport({id: 2, agent: 'PeerB', recipient: 'Owner', text: 'Question 2?'});
  assert.equal(ctx.waitingOnViewer.length, 2);
  ctx.rememberVisibleReport({id: 3, agent: 'Owner', recipient: 'Codex', text: 'Answer for Codex'});
  assert.deepEqual(ctx.waitingOnViewer.map(r => r.agent), ['PeerB']);
});

test('project options show every saved folder and copy only the chosen path', async () => {
  const copied = [];
  const context = vm.createContext({
    el: (tag, className, textContent) => ({
      tag, className, textContent, children: [],
      append(...nodes) { this.children.push(...nodes); },
      setAttribute(key, value) { this[key] = value; },
    }),
    navigator: {clipboard: {writeText: async path => copied.push(path)}},
  });
  vm.runInContext(block('function projectLocations(', '\n}'), context);
  assert.equal(context.projectLocations(' ; ').textContent, 'No folder saved');
  const list = context.projectLocations(' C:/Art Files ; /work/second ;');
  assert.equal(list.children.length, 4);
  assert.equal(list.children[0].textContent, 'C:/Art Files');
  assert.equal(list.children[2].textContent, '/work/second');
  await list.children[3].onclick();
  assert.deepEqual(copied, ['/work/second']);
  assert.equal(list.children[3].textContent, 'Copied');
  assert.match(html, /box\.append\(projectLocations\(p\.paths\)\)/);
});
