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
    await page.waitForFunction(() => document.querySelectorAll('.pagents li').length >= 1, null, {timeout: 8000});

    const roll = slug => page.locator('.proll[data-project="' + slug + '"]').innerText().catch(() => '');
    const alphaRoll = await roll('alpha'), betaRoll = await roll('beta');
    check('sidebar rollup shows working on Alpha and needs you / done on Beta', () => {
      assert.match(alphaRoll, /1 working/);
      assert.match(betaRoll, /1 needs you/);
      assert.match(betaRoll, /1 done/);
    });
    const alphaAgents = await page.locator('.pagents[data-project="alpha"] li').allInnerTexts();
    check('working agents stay listed under their own project', () => {
      assert.ok(alphaAgents.some(t => /Codex/.test(t) && /working/.test(t)), JSON.stringify(alphaAgents));
    });
    const betaAgents = await page.locator('.pagents[data-project="beta"] li').allInnerTexts();
    check('done agents are listed under their project with a Seen button', () => {
      assert.ok(betaAgents.some(t => /ClaudeCode/.test(t) && /done/.test(t)), JSON.stringify(betaAgents));
    });
    assert.equal(await page.locator('.pagents[data-project="beta"] .seen-btn').count(), 1);
    const needsColor = await page.locator('.proll[data-project="beta"] .rl-needs').evaluate(n => getComputedStyle(n).color);
    check('needs-you rollup is visually distinct', () => assert.ok(needsColor));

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
    await page.locator('.pagents[data-project="beta"] .seen-btn').first().click();
    await page.waitForFunction(() => !document.querySelector('.pagents[data-project="beta"] .seen-btn'), null, {timeout: 5000});
    const states = (await api('/api/agents')).agent_states;
    check('Seen marks the done state read on the hub', () => assert.equal(states.find(s => s.message_id === donePost.id).read, true));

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
