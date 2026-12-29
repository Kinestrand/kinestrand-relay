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
      value: values[name] || '', dataset: {}, textContent: '', focus() {}, classList: {remove() {}},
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
    fetch: async () => response({id: 12, project: "shared", recipient: "*"}), append: rows => rendered.push(...rows),
    workThread: 0, replyRoute: null, composeProject: () => 'shared', formatProjectName: slug => slug,
    sending: false, pendingImages: [], activeProject: {slug: 'shared'},
    fileUnderThread: text => text, renderPendingImages() {}, hideMentionMenu() {}, updateTargetLabel() {},
  });
  await ui.submit();
  assert.deepEqual(rendered, []);
  assert.equal(ui.$('routeResult').textContent, 'Saved #12 in shared → All agents · Read unconfirmed');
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

test('project folder controls use plain words', () => {
  assert.match(html, /No folder saved for this project\./);
  assert.match(html, /Copy this folder path/);
  assert.match(html, /Open this folder/);
  assert.doesNotMatch(html, /File Explorer|\bFinder\b|—/);
});

test('projectFolders keeps a drive-letter path whole and splits several folders', () => {
  const ui = vm.createContext({});
  vm.runInContext(block(
    'function projectFolders(paths) {',
    "return projectFolders(project && typeof project.paths === 'string' ? project.paths : '');\n}",
  ), ui);
  const cases = [
    ['', []],
    ['   ', []],
    ['C:\\Projects\\demo-suite', ['C:\\Projects\\demo-suite']],
    ['C:\\Demo;D:\\Other', ['C:\\Demo', 'D:\\Other']],
    ['C:/Demo;D:/Other', ['C:/Demo', 'D:/Other']],
    ['/opt/a;/opt/b', ['/opt/a', '/opt/b']],
    ['/opt/a\n/opt/b', ['/opt/a', '/opt/b']],
    ['/opt/a:/opt/b', ['/opt/a', '/opt/b']],
    ['/home/paul/My:Project', ['/home/paul/My:Project']],
    ['C:\\Demo;; D:\\Other ', ['C:\\Demo', 'D:\\Other']],
    ['C:\\Demo;C:\\Demo', ['C:\\Demo']],
    ['/opt/a: /opt/b', ['/opt/a', '/opt/b']],
  ];
  for (const [raw, expected] of cases) {
    assert.deepEqual([...ui.projectFolders(raw)], expected, JSON.stringify(raw));
  }
  assert.deepEqual([...ui.projectFolderList({folders: ['/opt/a', '/opt/b']})], ['/opt/a', '/opt/b']);
  assert.deepEqual([...ui.projectFolderList({paths: ''})], []);
  assert.deepEqual([...ui.projectFolderList(null)], []);
});

function folderPage(canReveal) {
  const copied = [];
  const posts = [];
  let lastSelected = '';
  function node(tag) {
    return {
      tag, type: '', className: '', textContent: '', title: '', hidden: false, value: '',
      children: [], isConnected: true, accept: '',
      append(...items) { this.children.push(...items); },
      replaceChildren(...items) { this.children = items; },
      setAttribute() {}, remove() {},
      select() { lastSelected = this.value; },
      classList: {add() {}, remove() {}},
      style: {},
    };
  }
  const nodes = new Map();
  function $(id) {
    if (!nodes.has(id)) nodes.set(id, node('div'));
    return nodes.get(id);
  }
  const page = vm.createContext({
    $, document: {createElement: node, body: {append() {}}, execCommand: () => true},
    navigator: {clipboard: {writeText: async text => { copied.push(text); }}},
    setTimeout() {},
    prefs: {hidden: [], icon: {}, color: {}, parent: {}},
    projectsList: [{slug: 'demo', name: 'Demo', paths: ''}],
    isRemovedProject: () => false,
    canReveal,
    openMenu: 'demo',
    postJSON: async (path, body) => { posts.push({path, body}); return {}; },
    loadProjects() {}, savePrefs() {}, renderProjectTree() {},
    el: (tag, className, text, title) => Object.assign(node(tag), {className: className || '', textContent: text || '', title: title || ''}),
    URL, Image: function Image() {}, prompt() { return null; }, confirm() { return false; },
  });
  vm.runInContext(block('function projectFolders(paths) {', '// The project menu closes'), page);
  return {page, copied, posts, $, lastSelected: () => lastSelected};
}

function allText(root) {
  const bits = [];
  const walk = node => {
    if (!node || typeof node !== 'object') return;
    if (typeof node.textContent === 'string' && node.textContent) bits.push(node.textContent);
    for (const child of node.children || []) walk(child);
  };
  walk(root);
  return bits.join('\n');
}

function buttonText(root) {
  const found = [];
  const walk = node => {
    if (!node || typeof node !== 'object') return;
    if (node.tag === 'button' || node.tag === 'BUTTON') found.push(node.textContent);
    for (const child of node.children || []) walk(child);
  };
  walk(root);
  return found;
}

test('the project menu shows each saved folder and reveal sends only the project and index', async () => {
  const ui = folderPage(true);
  const menu = ui.page.projectMenu({slug: 'demo', name: 'Demo', paths: 'C:\\Demo;D:\\Other'});
  assert.deepEqual(buttonText(menu).filter(label => label === 'Copy' || label === 'Reveal'), ['Copy', 'Reveal', 'Copy', 'Reveal']);
  const copies = [];
  const reveals = [];
  const walk = node => {
    if (!node || typeof node !== 'object') return;
    if (node.tag === 'button' && node.textContent === 'Copy') copies.push(node);
    if (node.tag === 'button' && node.textContent === 'Reveal') reveals.push(node);
    for (const child of node.children || []) walk(child);
  };
  walk(menu);
  await copies[1].onclick({stopPropagation() {}});
  assert.deepEqual(ui.copied, ['D:\\Other']);
  await reveals[0].onclick({stopPropagation() {}});
  assert.deepEqual(JSON.parse(JSON.stringify(ui.posts)), [{path: '/api/projects/reveal', body: {slug: 'demo', index: 0}}]);
  ui.page.renderProjectFolder({slug: 'demo', name: 'Demo', paths: ''});
  assert.match(allText(ui.$('projectFolder')), /No folder saved for this project\./);
  const hidden = folderPage(false);
  const quiet = hidden.page.projectMenu({slug: 'demo', name: 'Demo', paths: 'C:\\Demo'});
  assert.deepEqual(buttonText(quiet).filter(label => label === 'Reveal'), []);
  assert.ok(buttonText(quiet).includes('Copy'));
});

test('copy uses a text box when the clipboard refuses', async () => {
  const ui = folderPage(true);
  ui.page.navigator.clipboard.writeText = async () => { throw Error('denied'); };
  const menu = ui.page.projectMenu({slug: 'demo', name: 'Demo', paths: 'C:\\Demo'});
  const copy = [];
  const walk = node => {
    if (!node || typeof node !== 'object') return;
    if (node.tag === 'button' && node.textContent === 'Copy') copy.push(node);
    for (const child of node.children || []) walk(child);
  };
  walk(menu);
  await copy[0].onclick({stopPropagation() {}});
  assert.equal(ui.lastSelected(), 'C:\\Demo');
  assert.equal(copy[0].textContent, 'Copied');
  assert.equal(ui.copied.length, 0);
});

test('waiting cards use the server needs list and Dismiss clears one post', async () => {
  assert.doesNotMatch(html, /function asksViewer\(/);
  assert.doesNotMatch(html, /your \(call\|decision\|approval\|yes\|input\|choice\)/);
  const posts = [];
  const ctx = vm.createContext({
    latestByAgent: new Map(),
    latestByPair: new Map(),
    projectStats: new Map(),
    waitingOnViewer: [{id: 1, agent: 'Codex'}],
    viewerName: () => 'owner',
    OWNER: 'Owner',
    viewerAgent: () => 'Owner',
    postJSON: async (path, body) => { posts.push({path, body}); return {}; },
    loadWork: async () => {},
  });
  vm.runInContext(block('function applyServerNeeds(', '\n}'), ctx);
  vm.runInContext(block('function applyViewerReply(', '\n}'), ctx);
  vm.runInContext(block('function rememberVisibleReport(', '\n}'), ctx);
  vm.runInContext(block('async function dismissNeeds(', '\n}'), ctx);
  ctx.rememberVisibleReport({id: 90, agent: 'Codex', recipient: 'Owner', text: 'No merge and no restart without your yes'});
  ctx.rememberVisibleReport({id: 91, agent: 'Codex', recipient: 'Owner', text: 'Codex, can you rerun the suite?'});
  ctx.rememberVisibleReport({id: 92, agent: 'Codex', recipient: 'Owner', text: '#3254\nOwner, should I merge this?'});
  assert.deepEqual(ctx.waitingOnViewer, [{id: 1, agent: 'Codex'}], 'a loaded post must not flag itself');
  ctx.applyServerNeeds([
    {id: 92, agent: 'Codex', recipient: '*', text: '#3254\nOwner, should I merge this?', reason: 'Question for you', created: 10, project: 'Demo'},
    {id: 0, agent: 'Codex', text: 'skip'},
  ]);
  assert.equal(ctx.waitingOnViewer.length, 1);
  assert.equal(ctx.waitingOnViewer[0].reason, 'Question for you');
  assert.equal(ctx.waitingOnViewer[0].project, 'demo');
  await ctx.dismissNeeds(92);
  assert.equal(JSON.stringify(posts), JSON.stringify([{path: '/api/work', body: {agent: 'Owner', dismiss: 92}}]));
  const need = block('function needRow(', '\n}\n\nlet selectedGraph');
  const decision = block('function decisionCard(', '\n}');
  const dash = block('function renderDashboard(', '\n}\n\n// Fills the composer');
  for (const source of [need, decision, dash]) assert.match(source, /dismissButton\(/);
  assert.doesNotMatch(html, /Not for me/i);
  assert.match(decision, /state: item\.owner \? 'working' : 'open'/);
  assert.match(dash, /waitingQuestion\(a\.name\)/);
  assert.match(dash, /Question #' \+ asked\.id/);
});

test('one list feeds every needs-you count, and a blocked agent is not in it', () => {
  const page = vm.createContext({
    OWNER: 'Owner', NEEDS_STATE: 'needs Owner', viewerAgent: () => 'Owner', isOwnerName: name => name === 'Owner',
    viewerNames: () => ['owner'], projOf: m => String(m.project || 'shared').toLowerCase(),
    unansweredViewerMessages: () => [], latestByPair: new Map(), knownAgents: [],
    workNeeds: [{id: 5, agent: 'Codex', reason: 'Approval', project: 'alpha', text: 'Ship it?', created: 20},
      {id: 6, agent: 'Codex', reason: 'Decision', project: 'beta', text: 'Which color?', created: 30}],
    workItems: [{id: 2, state: 'needs Owner', title: 'Pick a plan', project: 'alpha', owner: 'Cursor', latest: {agent: 'Owner', text: 'Later'}, heard: 10},
      {id: 3, state: 'blocked', title: 'Stuck', project: 'alpha', heard: 40}],
    reportedStates: [{agent: 'Codex', state: 'blocked', project: 'alpha', message_id: 9, read: false},
      {agent: 'Cursor', state: 'blocked', project: 'alpha', message_id: 8, read: true}],
    doneForViewer: s => s.state === 'done' && !s.read, isAgentHidden: () => false, isWorking: () => false,
  });
  vm.runInContext(block('function needsYou(', '\n}'), page);
  vm.runInContext(block('function projectRollup(', '\n}'), page);
  assert.equal(JSON.stringify(page.needsYou().map(n => [n.ref, n.want])), JSON.stringify([['#6', 'Codex needs a decision'],
    ['#5', 'Codex wants your approval'], ['W-2', 'Cursor needs you']]));
  const alpha = page.projectRollup('alpha');
  assert.equal(alpha.needsCount, 2);
  assert.equal(alpha.blocked.length, 1, 'a cleared blocked report is not counted');
  page.isAgentHidden = name => name === 'Codex';
  assert.equal(page.projectRollup('alpha').blocked.length, 0, 'an agent you removed is not counted, because the list does not show it');
  assert.equal(page.projectRollup('beta').needsCount, 1);
  page.viewerAgent = () => 'Codex';
  assert.equal(page.needsYou().length, 2, 'assignments wait on the owner only');
});

test('one status per agent: blocked, waiting, working, done, idle, offline', () => {
  const now = Date.now() / 1000, report = (agent, state, project, extra = {}) => ({agent, state, project, message_id: 0, updated: now, read: false, ...extra});
  const page = vm.createContext({projectFilter: '', waitingOnViewer: [{id: 4, agent: 'Asker', project: 'alpha'}], loadedMessages: new Map(),
    latestByAgent: new Map([['Gateway', {created: now - 60}], ['Old', {created: now - 9000}]]),
    latestByPair: new Map([['Gateway\nalpha', {created: now - 60}]]),
    reportedStates: [report('Stuck', 'blocked', 'alpha'), report('Stuck', 'done', 'beta'), report('Busy', 'working', 'alpha'), report('Busy', 'done', 'beta'),
      report('Finished', 'done', 'beta'), report('Finished', 'done', 'beta', {updated: now - 5}), report('Read', 'done', 'beta', {read: true})]});
  for (const [start, end] of [['const blockedReport = ', '[0];'], ['function agentFlags(', '\n}'], ['function doneForViewer(', '}\n'], ['function canClear(', '}\n'],
    ['function waitingQuestion(', '\n}'], ['const postedLately = ', '\n}'], ['function agentState(', '\n}'],
    ['const inState = ', "'done'));"]]) vm.runInContext(block(start, end), page);
  const state = (name, online = false, project = '') => page.agentState({name, online}, project);
  assert.deepEqual(['Stuck', 'Asker', 'Busy', 'Finished', 'Read', 'Old'].map(n => state(n)), ['stuck', 'waiting', 'working', 'done', 'silent', 'silent']);
  assert.equal(state('Gateway'), 'working', 'a post one minute ago is not offline, heartbeat or not');
  assert.equal(state('Gateway', false, 'beta'), 'silent', 'work in one project does not show in another');
  assert.equal(state('Old', true), 'idle');
  page.reportedStates.push(report('Gateway', 'done', 'alpha'));
  assert.equal(state('Gateway', false, 'alpha'), 'done', 'the post that says done is not work in progress');
  assert.equal(vm.runInContext("inState({name: 'Busy'}, 'done') && inState({name: 'Busy'}, 'working') && !inState({name: 'Busy'}, 'done', 'alpha')", page), true,
    'a count and the list it opens agree when one agent is both working and done');
  assert.equal(state('Stuck', false, 'beta'), 'done', 'a block counts only in its own project');
  assert.equal(JSON.stringify(page.agentFlags('finished').map(f => [f.report.project, f.count])), '[["beta",2]]', 'two results in one project are one row');
});

test('the composer warns only when a named online agent has windows open elsewhere', () => {
  const page = vm.createContext({knownAgents: [
    {name: 'Codex', online: true, projects: ['Beta']}, {name: 'Cursor', online: true, projects: []},
    {name: 'Pi', online: true}, {name: 'Qwen', online: false, projects: ['beta']},
  ]});
  vm.runInContext(block('const openProjects = ', ' : [];'), page);
  vm.runInContext(block('function withoutWindow(', '\n}'), page);
  const away = (...args) => JSON.stringify(page.withoutWindow(...args));
  assert.equal(away(['codex', 'Cursor', 'Pi', 'Qwen', 'Nobody'], 'alpha'), '["Codex"]');
  assert.equal(away(['Codex'], 'beta'), '[]');
  assert.equal(away([], 'alpha'), '[]');
  Object.assign(page, {isOwnerName: name => name === 'Owner', postedLately: post => !!post, latestByAgent: new Map([['Gateway', {}]]),
    formatProjectName: slug => slug.toUpperCase()});
  page.knownAgents.push({name: 'Gateway', online: false});
  vm.runInContext(block('function targetWarning(', '\n}'), page);
  assert.equal(page.targetWarning(['Codex', 'Qwen', 'Nobody'], 'alpha'), 'Codex has no window open in ALPHA. Qwen is offline. Nobody is not an agent here');
  assert.equal(page.targetWarning(['Owner', 'Gateway', 'Cur', 'Cursor'], 'alpha'), '', 'no warning for the owner, an agent that just posted, or a half-typed name');
});

test('the Asked clock and the card name the same question, and a reply clears it', () => {
  const ctx = vm.createContext({
    projectFilter: '',
    waitingOnViewer: [
      {id: 11, agent: 'Codex', text: 'Which folder should this use?', created: 1796830280, reason: 'Question for you'},
      {id: 8, agent: 'PeerA', text: 'PeerA, pick a color?', created: 1796830000, reason: 'Question for you'},
    ],
    viewerName: () => 'owner',
  });
  vm.runInContext(block('function waitingQuestion(', '\n}'), ctx);
  vm.runInContext(block('function applyViewerReply(', '\n}'), ctx);
  ctx.waitingOnViewer.unshift({id: 14, agent: 'Codex', created: 1796832500, text: 'New question?'});
  assert.equal(ctx.waitingQuestion('Codex').id, 14);
  ctx.applyViewerReply({agent: 'Owner', recipient: 'Codex', text: 'Blue.'});
  ctx.applyViewerReply({agent: 'Owner', recipient: 'Codex', text: 'Re #14: blue.'});
  const asked = ctx.waitingQuestion('Codex');
  assert.equal(asked.id, 11);
  assert.equal(asked.created, 1796830280);
  assert.equal(asked.text, 'Which folder should this use?');
  ctx.applyViewerReply({agent: 'Codex', recipient: 'Owner', text: 'Posted the files. Nothing to decide.', created: 1796832511});
  assert.equal(ctx.waitingQuestion('Codex').id, 11, 'a newer post from the agent must not clear the question');
  ctx.applyViewerReply({agent: 'Owner', recipient: '*', text: 'See #3526 for the screenshots'});
  assert.equal(ctx.waitingQuestion('Codex').id, 11, 'a different number is not an answer to this question');
  ctx.applyViewerReply({agent: 'Owner', recipient: 'Codex', text: 'Re #11: use that folder'});
  assert.equal(ctx.waitingQuestion('Codex'), null);
  assert.equal(ctx.waitingQuestion('PeerA').id, 8);
  ctx.waitingOnViewer.push({id: 12, agent: 'Codex', text: 'Owner, one more choice?', created: 1796832600, reason: 'Decision'});
  ctx.applyViewerReply({agent: 'Owner', recipient: 'Codex', text: 'Go ahead.'});
  assert.equal(ctx.waitingQuestion('Codex'), null);
  assert.equal(ctx.waitingQuestion('PeerA').id, 8);
});
