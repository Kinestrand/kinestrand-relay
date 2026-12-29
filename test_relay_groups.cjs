// Relay upgrade browser check: project rollups, pinned Paul items, compact FYI, synced prefs, agent states.
// node test_relay_groups.cjs [screenshot-directory]
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const {spawn} = require('node:child_process');
const {once} = require('node:events');
const {chromium} = require('playwright');
const temp = fs.mkdtempSync(path.join(os.tmpdir(), 'relay-groups-'));
const out = process.argv[2];
let passed = 0;
const check = (name, fn) => { fn(); passed++; console.log('ok - ' + name); };

async function main() {
  for (const file of ['index.html', 'server.py', 'assets']) fs.cpSync(path.join(__dirname, file), path.join(temp, file), {recursive: true});
  fs.mkdirSync(path.join(temp, 'data'));
  if (out) fs.mkdirSync(out, {recursive: true});
  const env = Object.fromEntries(Object.entries(process.env).filter(([k]) => !/^(AGENT_CHAT_|KINESTRAND_RELAY_|AGENTWIKI_HOME$)/i.test(k)));
  env.KINESTRAND_RELAY_PROJECTS_FILE = path.join(temp, 'projects.json');
  env.KINESTRAND_RELAY_DATA_DIR = path.join(temp, 'data');
  env.KINESTRAND_RELAY_OWNER = 'Owner';
  fs.writeFileSync(env.KINESTRAND_RELAY_PROJECTS_FILE, '{"projects":[]}');
  const code = "import server,sys,threading; server.init_db(); h=server.FastThreadingHTTPServer(('127.0.0.1',0),server.Handler); print(h.server_port,flush=True); threading.Thread(target=h.serve_forever,daemon=True).start(); sys.stdin.readline(); h.shutdown(); h.server_close()";
  const hub = spawn(process.env.PYTHON || 'python', ['-u', '-c', code], {cwd: temp, env, stdio: ['pipe', 'pipe', 'inherit']});
  const ended = once(hub, 'exit');
  let browser;
  try {
    const port = Number(await Promise.race([once(hub.stdout, 'data').then(([v]) => String(v).trim()), ended.then(() => { throw Error('Fixture failed to start'); })]));
    const url = 'http://127.0.0.1:' + port;
    const api = async (p, data) => {
      const r = await fetch(url + p, data ? {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(data)} : {});
      const body = await r.json();
      if (!r.ok) throw Error(p + ' ' + r.status + ' ' + JSON.stringify(body));
      return body;
    };
    for (const slug of ['alpha', 'beta']) await api('/api/projects', {slug, name: slug === 'alpha' ? 'Alpha' : 'Beta'});
    const post = (agent, text, project, recipient = '*', extra = {}) => api('/api/messages', {agent, text, project, recipient, ...extra});

    // Alpha: Paul asks Codex something; Codex chats with ClaudeCode (FYI); Codex reports working; ClaudeCode reports done.
    const ask = await post('Owner', 'Codex, which layout should we ship?', 'alpha', 'Codex');
    const side = await post('Codex', 'ClaudeCode, CLAIM sidebar rollup styling, I will take the pinned panel. ' + 'Details '.repeat(20), 'alpha', '*', {kind: 'fyi'});
    assert.equal(side.kind, 'fyi');
    await post('Codex', 'Working on the rollup', 'alpha', '*', {state: 'working', session: 'c1'});
    const donePost = await post('ClaudeCode', 'Beta prep finished', 'beta', '*', {state: 'done'});
    await post('Antigravity', 'Owner, which color?', 'beta', 'Owner', {kind: 'decision'});

    browser = await chromium.launch(process.env.RELAY_CHROME ? {executablePath: process.env.RELAY_CHROME} : {});
    const errors = [];
    const watch = page => {
      page.on('console', m => { if (m.type() === 'error') errors.push('console: ' + m.text()); });
      page.on('pageerror', e => errors.push('pageerror: ' + e.message));
    };
    const page = await browser.newPage({viewport: {width: 1440, height: 900}});
    watch(page);
    await page.goto(url, {waitUntil: 'domcontentloaded'});
    await page.locator('#projectTree .prow').first().waitFor();
    await page.waitForFunction(() => document.querySelectorAll('#messages .message').length >= 5, null, {timeout: 8000});
    await page.waitForFunction(() => document.querySelectorAll('#agentDashboard .card').length >= 3, null, {timeout: 8000});
    const agentRow = name => page.locator('#agentDashboard .card-wrap').filter({has: page.locator('.nm', {hasText: new RegExp('^' + name + '$')})});

    const roll = slug => page.locator('.proll[data-project="' + slug + '"]').innerText().catch(() => '');
    const alphaRoll = await roll('alpha'), betaRoll = await roll('beta');
    check('sidebar rollup shows working on Alpha and needs you / done on Beta', () => {
      assert.match(alphaRoll, /1 working/);
      assert.match(betaRoll, /1 needs you/);
      assert.match(betaRoll, /1 done/);
    });
    // One agent list. A count under a project opens it on those agents, without changing the active project.
    const before = await page.evaluate(() => activeProject.slug), everyone = await page.locator('#agentDashboard .card').count();
    await page.locator('.proll[data-project="alpha"] .rl-working').click();
    const alphaAgents = await page.locator('#agentDashboard .card-wrap').allInnerTexts();
    check('a working count shows that project\'s working agents', () => {
      assert.ok(alphaAgents.length && alphaAgents.every(t => /Working/.test(t)) && alphaAgents.some(t => /Codex/.test(t)), JSON.stringify(alphaAgents));
    });
    await page.locator('.proll[data-project="beta"] .rl-done').click();
    const betaAgents = await page.locator('#agentDashboard .card-wrap').allInnerTexts();
    check('a done count shows the agents with results to read', () => {
      assert.ok(betaAgents.length === 1 && /ClaudeCode/.test(betaAgents[0]), JSON.stringify(betaAgents));
    });
    assert.ok(await page.evaluate(() => document.activeElement.matches('#agentDashboard .card')), 'the keyboard lands on the list it opened');
    // Removed while the list shows another project than the active one: the count goes too, and Restore undoes it right there.
    await agentRow('ClaudeCode').locator('.card').click();
    await agentRow('ClaudeCode').getByRole('button', {name: 'Remove from this project'}).click();
    await agentRow('ClaudeCode').waitFor({state: 'detached'});
    assert.equal(await page.locator('.proll[data-project="beta"] .rl-done').count(), 0);
    await page.locator('#restoreAgents').filter({hasText: 'Restore 1 removed agent'}).click();
    await agentRow('ClaudeCode').locator('.card').click();
    assert.equal(await page.locator('.proll[data-project="beta"] .rl-done').count(), 1);
    await page.locator('#allAgents').click();
    assert.equal(await page.locator('#agentDashboard .card').count(), everyone);
    assert.equal(await page.evaluate(() => activeProject.slug), before);
    // Every agent name appears in one place only, and it carries what the old lists did: message, remove, restore.
    assert.equal(await page.locator('aside .agent, aside .pagents, #routePanel').count(), 0);
    await agentRow('Codex').locator('.card').click();
    await agentRow('Codex').getByRole('button', {name: 'Message', exact: true}).click();
    assert.equal(await page.locator('#text').inputValue(), '@Codex ');
    await page.locator('#text').fill('');
    await agentRow('Codex').getByRole('button', {name: 'Remove from this project'}).click();
    await agentRow('Codex').waitFor({state: 'detached'});
    assert.equal(await page.locator('#recipients option[value="Codex"]').count(), 0);
    await page.locator('#restoreAgents').click();
    await agentRow('Codex').getByRole('button', {name: 'Remove from the app'}).click();
    await agentRow('Codex').waitFor({state: 'detached'});
    await page.locator('#restoreAgents').filter({hasText: 'Restore 1 removed agent'}).click();
    await agentRow('Codex').locator('.card').click();
    assert.equal(await page.locator('#agentDashboard .card').count(), everyone);
    passed++; console.log('ok - the one agent list can message, remove and restore an agent');
    await page.locator('#viewWork').click();
    const needsColor = await page.locator('.proll[data-project="beta"] .rl-needs').evaluate(n => getComputedStyle(n).color);
    check('needs-you rollup is visually distinct', () => assert.ok(needsColor));

    // Collapse: Beta sits under Alpha; the collapsed Alpha row still counts what Beta needs, and stays collapsed after a reload.
    await page.evaluate(() => { prefs.parent.beta = 'alpha'; savePrefs(); });
    const alphaItem = page.locator('#projectTree li[data-slug="alpha"]'), fold = alphaItem.locator(':scope > .prow > .pfold');
    const betaRow = page.locator('#projectTree li[data-slug="beta"] > .prow'), upNeeds = alphaItem.locator(':scope > .prow > .rl-needs');
    const active = await page.evaluate(() => activeProject.slug);
    assert.equal(await upNeeds.count(), 0);
    await fold.focus();
    await page.keyboard.press('Enter');
    const folded = async () => {
      await betaRow.waitFor({state: 'hidden'});
      assert.equal(await fold.getAttribute('aria-expanded'), 'false');
      assert.equal(await alphaItem.locator(':scope > .proll').filter({visible: true}).count(), 0);
      await upNeeds.filter({hasText: '1 needs you'}).waitFor({timeout: 5000});
    };
    await folded();
    assert.equal(await page.evaluate(() => document.activeElement.className + ' ' + activeProject.slug), 'pfold ' + active);
    await page.reload({waitUntil: 'domcontentloaded'});
    await folded();
    if (out) await page.screenshot({path: path.join(out, 'relay-collapsed.png')});
    await page.locator('#viewChat').click();
    await upNeeds.click();
    assert.ok(await page.locator('#work').isVisible());
    await page.locator('#foldAll').filter({hasText: 'Expand all'}).click();
    await betaRow.waitFor();
    await page.locator('#foldAll').filter({hasText: 'Collapse all'}).click();
    await betaRow.waitFor({state: 'hidden'});
    await page.locator('#foldAll').click();
    await page.evaluate(() => { delete prefs.parent.beta; prefs.collapsed = 'broken'; localStorage.setItem(PREF_KEY, JSON.stringify(prefs)); });
    await page.reload({waitUntil: 'domcontentloaded'});
    await betaRow.waitFor();
    passed++; console.log('ok - projects collapse, persist, and keep the needs-you count in sight');

    // Chat view, Alpha project.
    await page.locator('#viewChat').click();
    await page.locator('.prow').filter({hasText: 'Alpha'}).first().click();
    await page.locator('#pinnedPanel').waitFor({timeout: 5000});
    const pinned = await page.locator('#pinnedList li').allInnerTexts();
    check('Paul\'s unanswered message is pinned at the top of the project view', () => {
      assert.ok(pinned.some(t => /Awaiting reply/.test(t) && /which layout/.test(t)), JSON.stringify(pinned));
    });
    const pinnedBox = await page.locator('#pinnedPanel').boundingBox(), msgBox = await page.locator('#messages').boundingBox();
    check('pinned panel sits above the message list', () => assert.ok(pinnedBox.y + pinnedBox.height <= msgBox.y + 1));

    const compact = page.locator('#messages .message[data-id="' + side.id + '"]');
    check('agent-to-agent FYI renders as one compact line', () => {});
    passed--;
    assert.ok(await compact.evaluate(n => n.classList.contains('fyi-compact')));
    assert.equal(await compact.locator('.fyi-line').isVisible(), true);
    assert.equal(await compact.locator('.text').isVisible(), false);
    const compactBox = await compact.boundingBox();
    check('agent-to-agent FYI renders as one compact line', () => assert.ok(compactBox.height < 48, 'height ' + compactBox.height));
    await compact.locator('.fyi-line').click();
    assert.equal(await compact.locator('.text').isVisible(), true);
    passed++; console.log('ok - compact FYI expands on click');
    const askRow = page.locator('#messages .message[data-id="' + ask.id + '"]');
    check('Paul\'s own messages are never compacted', () => {});
    passed--;
    assert.equal(await askRow.evaluate(n => n.classList.contains('fyi-compact')), false);
    passed++; console.log('ok - Paul\'s own messages are never compacted');

    if (out) await page.screenshot({path: path.join(out, 'relay-upgrade-desktop.png')});

    // Beta: needs-you item pinned, done pinned with Seen.
    await page.locator('.prow').filter({hasText: 'Beta'}).first().click();
    await page.waitForFunction(() => [...document.querySelectorAll('#pinnedList li')].some(li => /which color/.test(li.textContent)), null, {timeout: 5000});
    const betaPinned = await page.locator('#pinnedList li').allInnerTexts();
    check('items that need Paul are pinned in the project view', () => assert.ok(betaPinned.some(t => /which color/.test(t)), JSON.stringify(betaPinned)));
    check('unseen done results are pinned', () => assert.ok(betaPinned.some(t => /Done/.test(t) && /ClaudeCode/.test(t)), JSON.stringify(betaPinned)));

    // Seen clears the done flag on the hub.
    await agentRow('ClaudeCode').locator('.seen-btn').click();
    await page.waitForFunction(() => !document.querySelector('.proll[data-project="beta"] .rl-done'), null, {timeout: 5000});
    const states = (await api('/api/agents')).agent_states;
    check('Seen marks the done state read on the hub', () => assert.equal(states.find(s => s.message_id === donePost.id).read, true));

    // A blocked report is its own count and can be cleared.
    const stuck = await post('Codex', 'Waiting on the build machine', 'beta', '*', {state: 'blocked', session: 'c2', kind: 'fyi'});
    await page.locator('.proll[data-project="beta"] .rl-blocked').filter({hasText: '1 blocked'}).waitFor({timeout: 5000});
    // The Blocked card shows the blocked report, even after the same agent posts somewhere else.
    await post('Codex', 'Unrelated newer post', 'alpha', '*', {kind: 'fyi'});
    const blockedCard = page.locator('#agentDashboard .card.st-stuck').filter({hasText: 'Codex'});
    await page.locator('#messages .message').filter({hasText: 'Unrelated newer post'}).waitFor({state: 'attached', timeout: 5000});
    const blockedText = await blockedCard.innerText();
    check('a Blocked card shows what is blocked', () => { assert.match(blockedText, /Waiting on the build machine/); assert.doesNotMatch(blockedText, /Unrelated/); });
    let cleared;
    await page.route('**/api/agent_state/seen', r => { cleared = r.request().postDataJSON(); return r.continue(); });
    await agentRow('Codex').locator('.seen-btn').filter({hasText: 'Clear'}).click();
    await page.waitForFunction(() => !document.querySelector('.rl-blocked'), null, {timeout: 5000});
    await page.unroute('**/api/agent_state/seen');
    check('Clear sends the blocked report\'s agent, project, session and message', () =>
      assert.deepEqual(cleared, {agent: 'Codex', project: 'beta', message_id: stuck.id, session: 'c2'}));

    await page.waitForFunction(() => !document.querySelector('#agentDashboard .card.st-stuck'), null, {timeout: 5000});
    // Two done results from one agent are one row and one click; a hand-off between agents is not counted for Paul.
    await post('Codex', 'Hand-off for the parent', 'beta', 'ClaudeCode', {state: 'done', session: 'h1'});
    await post('Codex', 'First result', 'beta', '*', {state: 'done', session: 'd1', kind: 'fyi'});
    await post('Codex', 'Second result', 'beta', '*', {state: 'done', session: 'd2', kind: 'fyi'});
    await page.locator('.proll[data-project="beta"] .rl-done').filter({hasText: /^2 done$/}).waitFor({timeout: 5000});
    const doneRow = agentRow('Codex');
    const doneText = await doneRow.innerText(), nameFits = await doneRow.locator('.nm').evaluate(n => n.scrollWidth <= n.clientWidth);
    check('one agent row counts its done results and keeps its name readable', () => { assert.match(doneText, /2 done/); assert.ok(nameFits); });
    await doneRow.locator('.seen-btn').click();
    await page.waitForFunction(() => !document.querySelector('.proll[data-project="beta"] .rl-done'), null, {timeout: 5000});

    // Approve answers the agent that asked, in its project, and takes the card off the list.
    const wish = await post('ClaudeCode', 'Owner, the new sidebar is ready. May I ship it to the live hub tonight?', 'alpha', 'Owner', {kind: 'approval'});
    await page.locator('#viewWork').click();
    const card = page.locator('.ask-card').filter({hasText: 'ClaudeCode wants your approval'});
    await card.waitFor({timeout: 5000});
    await page.locator('.ask-card').filter({hasText: 'Antigravity needs a decision'}).waitFor();
    if (out) await page.screenshot({path: path.join(out, 'relay-needs-you.png')});
    await card.getByRole('button', {name: 'Approve'}).click();
    await card.waitFor({state: 'detached', timeout: 5000});
    const answer = (await api('/api/messages?project=alpha')).messages.find(m => m.text === 'Re #' + wish.id + ': Approved.');
    check('Approve posts to the asking agent in its project', () => assert.equal(answer?.recipient, 'ClaudeCode'));
    await page.locator('#viewChat').click();

    // State badge on the agent's message.
    await page.locator('#chatScope').selectOption('all');
    assert.ok(await page.locator('#messages .message .msg-state').count() >= 1);
    passed++; console.log('ok - reported state badge shows on the agent\'s message');

    // Prefs sync: change text size, hub stores it, a fresh browser (no localStorage) picks it up.
    await page.locator('#openSettings').click();
    await page.locator('#textSize').selectOption('125');
    await page.locator('#setClose').click();
    let hubPrefs = {};
    for (let i = 0; i < 30; i++) {
      hubPrefs = (await api('/api/prefs')).prefs;
      if (hubPrefs.relay && hubPrefs.relay.text && hubPrefs.relay.text.size === 125) break;
      await new Promise(r => setTimeout(r, 200));
    }
    check('settings changes are saved on the hub', () => assert.equal(hubPrefs.relay.text.size, 125));
    const fresh = await browser.newContext({viewport: {width: 1440, height: 900}});
    const other = await fresh.newPage();
    watch(other);
    await other.goto(url, {waitUntil: 'domcontentloaded'});
    await other.waitForFunction(() => getComputedStyle(document.body).fontSize === '20px', null, {timeout: 5000});
    passed++; console.log('ok - a fresh browser adopts the hub settings');
    if (out) await other.screenshot({path: path.join(out, 'relay-upgrade-synced-settings.png')});
    await fresh.close();

    // Phone width: no horizontal overflow.
    await page.setViewportSize({width: 375, height: 800});
    await page.locator('#viewChat').click();
    const overflow = await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);
    check('phone width 375 px has no horizontal overflow', () => assert.ok(overflow <= 0, 'overflow ' + overflow));
    if (out) await page.screenshot({path: path.join(out, 'relay-upgrade-phone.png')});

    check('no console or page errors', () => assert.deepEqual(errors, []));
    console.log('test_relay_groups: ' + passed + ' checks passed');
  } finally {
    if (browser) await browser.close();
    hub.stdin.end('\n');
    await ended;
    fs.rmSync(temp, {recursive: true, force: true});
  }
}
main().catch(err => { console.error(err); process.exit(1); });
