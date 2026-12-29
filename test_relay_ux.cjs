// Optional browser regression check. Uses installed Playwright and axe-core.
// node test_relay_ux.cjs [evidence-directory]
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const {spawn} = require('node:child_process');
const {once} = require('node:events');
const {chromium} = require('playwright');
const temp = fs.mkdtempSync(path.join(os.tmpdir(), 'relay-ux-'));
const out = process.argv[2];
async function test() {
  for (const file of ['index.html','server.py','assets']) fs.cpSync(path.join(__dirname,file),path.join(temp,file),{recursive:true});
  if(out) fs.mkdirSync(out,{recursive:true});
  const env = Object.fromEntries(Object.entries(process.env).filter(([k])=>! /^(AGENT_CHAT_|KINESTRAND_RELAY_|AGENTWIKI_HOME$)/i.test(k)));
  env.KINESTRAND_RELAY_PROJECTS_FILE = path.join(temp,'projects.json');
  fs.writeFileSync(env.KINESTRAND_RELAY_PROJECTS_FILE,'{"projects":[]}');
  const code = "import server,sys,threading; server.init_db(); h=server.FastThreadingHTTPServer(('127.0.0.1',0),server.Handler); print(h.server_port,flush=True); threading.Thread(target=h.serve_forever,daemon=True).start(); sys.stdin.readline(); h.shutdown(); h.server_close()";
  const hub = spawn(process.env.PYTHON || 'python',['-u','-c',code],{cwd:temp,env,stdio:['pipe','pipe','inherit']});
  const ended = once(hub,'exit');
  let browser;
  try {
    const port = Number(await Promise.race([once(hub.stdout,'data').then(([v])=>String(v).trim()),ended.then(()=>{throw Error('Fixture failed to start')})]));
    const url = 'http://127.0.0.1:'+port;
    browser = await chromium.launch(process.env.RELAY_CHROME ? {executablePath:process.env.RELAY_CHROME} : {});
    const page = await browser.newPage({viewport:{width:390,height:844},isMobile:true,hasTouch:true});
    const el = id => page.locator('#'+id);
    const shot = name => out && page.screenshot({path:path.join(out,name+'.png')});
    await page.goto(url,{waitUntil:'domcontentloaded'});
    await el('viewChat').waitFor();
    const chat = await el('viewChat').boundingBox();
    assert.ok(chat.y+chat.height<=110,JSON.stringify(chat));
    assert.equal(await el('roomControls').isVisible(),false);
    await el('quiet').waitFor({timeout:3000});
    await shot('phone-first-screen');
    const empty = await browser.newPage({viewport:{width:1440,height:900}});
    await empty.goto(url,{waitUntil:'domcontentloaded'});
    await empty.locator('#quiet').waitFor({timeout:3000});
    assert.equal(await empty.locator('.connect-help').count(),1);
    assert.equal(await empty.locator('#workAdd:visible').count(),1);
    assert.ok(await empty.evaluate(async()=> (await document.fonts.load('700 17px RelayDisplay')).length > 0 || !navigator.userAgent.includes('Windows')));
    assert.deepEqual(await empty.evaluate(() => ['body','h1','#roomTitle'].map(selector =>
      getComputedStyle(document.querySelector(selector)).fontSize)), ['16px','21px','17px']);
    assert.equal(await empty.locator('#roomForm, #projectDashboard').count(),0);
    assert.equal(await empty.locator('#settings #identity').count(),1);
    for(const place of ['#agentDashboard']) {
      const help = empty.locator(place + ' .connect-help details');
      await help.locator('summary').click();
      await empty.evaluate(() => { renderAgents([]); lastRender=''; renderDashboard(); });
      assert.ok(await help.locator('code').isVisible());
      await help.locator('summary').click();
    }
    if(out) await empty.screenshot({path:path.join(out,'desktop-empty.png')});
    await empty.request.post(url+'/api/room/project',{data:{room:'design',project:'kinestrand-relay',agent:'Owner'}});
    await empty.evaluate(() => loadProjects());
    await empty.locator('.prow').filter({hasText:'Kinestrand Relay'}).first().click();
    await empty.locator('#roomTitle').filter({hasText:'design'}).waitFor({timeout:3000});
    await empty.locator('.prow').filter({hasText:'Shared'}).first().click();
    await empty.locator('#roomTitle').filter({hasText:'general'}).waitFor({state:'hidden',timeout:3000});
    // Text settings: font, size and bold apply at once, survive a reload, and a bad saved value falls back.
    const look = () => empty.evaluate(() => { const b = getComputedStyle(document.body); return [b.fontSize, getComputedStyle(document.querySelector('h1')).fontSize, b.fontWeight, b.fontFamily.split(',')[0].replace(/"/g, '')]; });
    await empty.locator('#openSettings').click();
    await empty.locator('#textSize').selectOption('80');
    await empty.locator('#textFont').selectOption('Verdana');
    await empty.locator('#textBold').check();
    assert.deepEqual(await look(), ['12.8px', '16.8px', '700', 'Verdana']);
    if(out) await empty.screenshot({path:path.join(out,'desktop-text-settings.png')});
    await empty.reload({waitUntil:'domcontentloaded'});
    await empty.locator('#quiet').waitFor({timeout:3000});
    assert.deepEqual(await look(), ['12.8px', '16.8px', '700', 'Verdana']);
    assert.deepEqual(await empty.evaluate(() => [textFont.value, textSize.value, textBold.checked]), ['Verdana', '80', true]);
    await empty.evaluate(() => { const v = JSON.parse(localStorage.getItem('kinestrand-relay-prefs')); v.text = {font: 'Times New Roman', size: 999, bold: 'yes'}; localStorage.setItem('kinestrand-relay-prefs', JSON.stringify(v)); });
    await empty.reload({waitUntil:'domcontentloaded'});
    await empty.locator('#quiet').waitFor({timeout:3000});
    assert.deepEqual((await look()).slice(0, 3), ['16px', '21px', '400']);
    assert.notEqual((await look())[3], 'Times New Roman');
    await empty.close();
    await el('roomMenu').click();
    await el('toggleAddProj').waitFor();
    await el('roomMenuClose').click();
    assert.equal(await el('roomControls').isVisible(),false);
    await el('viewChat').click();
    await el('text').fill('Phone draft');
    await el('roomMenu').click(); await page.keyboard.press('Escape');
    assert.equal(await el('text').inputValue(),'Phone draft');
    await el('viewWork').click();
    await el('workAdd').click(); await el('workName').fill('Confirm assignment');
    await page.route('**/api/work',r=>r.request().method()==='POST'?r.fulfill({status:503,contentType:'application/json',body:'{"error":"Try again"}'}):r.continue());
    await el('workEditSave').click(); await el('workEditStatus').filter({hasText:'Try again'}).waitFor();
    assert.equal(await el('workSaved').textContent(),'');
    await page.unroute('**/api/work');
    await el('workEditSave').click();
    await el('workSaved').filter({hasText:/^Created W-\d+ Confirm assignment$/}).waitFor();
    await shot('assignment-confirmation');
    const confirmation=await el('workSaved').innerText();
    await page.reload({waitUntil:'domcontentloaded'});
    await page.getByText('Other assignments',{exact:true}).click();
    await el('workList').getByText(confirmation.replace('Created ',''),{exact:true}).waitFor();
    const desktop=await browser.newPage({viewport:{width:1440,height:900}});
    await desktop.route('**/api/projects?*', async route => {
      await desktop.locator('#graphCount').filter({hasText:/1 active/}).waitFor({timeout:3000});
      await route.continue();
    });
    await desktop.goto(url,{waitUntil:'domcontentloaded'});
    await desktop.locator('#graphCount').filter({hasText:/^1 active of 2$/}).waitFor({timeout:4000});
    assert.equal(await desktop.locator('#projectCount').count(),0);
    if(out) await desktop.screenshot({path:path.join(out,'one-assignment.png')});
    const bar=desktop.locator('#dashResize');
    const width=async()=>Math.round((await desktop.locator('#dashboard').boundingBox()).width);
    const checked=async()=>{const w=await width();assert.equal(await bar.getAttribute('aria-valuenow'),String(w));assert.equal(await bar.getAttribute('aria-valuetext'),w+' pixels');return w};
    const initial=await checked();await bar.focus();await desktop.keyboard.press('ArrowLeft');assert.equal(await checked(),initial+40);
    let box=await bar.boundingBox();await desktop.mouse.move(box.x+box.width/2,box.y+80);await desktop.mouse.down();await desktop.mouse.move(box.x-74,box.y+80);const dragged=await checked();await desktop.mouse.up();assert.notEqual(dragged,initial+40);
    await desktop.reload({waitUntil:'domcontentloaded'});assert.equal(await checked(),dragged);
    await bar.dblclick();assert.equal(await checked(),initial);
    await desktop.addScriptTag({path:require.resolve('axe-core/axe.min.js')});
    const violations=await desktop.evaluate(async()=>(await axe.run(document,{runOnly:['aria-required-attr']})).violations.map(v=>v.id));
    assert.deepEqual(violations,[]);
    await page.setViewportSize({width:1200,height:800});
    await el('roomControls').waitFor();assert.equal(await el('roomMenu').isVisible(),false);

    const alerts = await browser.newPage();
    await alerts.addInitScript(() => {
      window.notices = [];
      window.Notification = class {
        static permission = 'granted';
        constructor(title, options) { this.options = options; window.notices.push(this); }
        close() { this.closed = true; }
      };
    });
    let inbox = {work:[], needs:[], states:[]};
    await alerts.route('**/api/work?*', r=>r.fulfill({json: inbox}));
    await alerts.goto(url,{waitUntil:'domcontentloaded'});
    await alerts.locator('#viewChat').click();
    const update = async id => {
      inbox.needs = id ? [{id, agent:'Test', project:'shared', created:1700000000, text:'Ask '+id}] : [];
      await alerts.evaluate(()=>loadWork());
    };
    await update(901);
    await alerts.locator('#attnToast').waitFor({timeout:4000});
    await update(0);
    assert.equal(await alerts.locator('#attnToast').count(),0,'A resolved question left a stale popup');
    assert.ok(await alerts.evaluate(()=>window.notices[0].closed));
    await update(902);
    assert.equal(await alerts.title(),'(1) Kinestrand Relay');
    await update(903);
    assert.ok(await alerts.evaluate(()=>window.notices[1].closed));
    await alerts.evaluate(()=>window.notices[2].onclick());
    assert.ok(await alerts.locator('#work').isVisible());
    assert.equal(await alerts.evaluate(()=>document.activeElement.dataset.key),'r:903');
    assert.equal(await alerts.locator('#attnToast').count(),0);
    await alerts.locator('#viewChat').click();
    inbox.work=[{id:903,title:'Check export',state:await alerts.evaluate(()=>NEEDS_STATE),project:'shared',heard:1700000000}];
    await update(0);
    await alerts.locator('#attnToast button').first().click({timeout:4000});
    assert.equal(await alerts.evaluate(()=>document.activeElement.dataset.key),'d:review:903');
    await alerts.close();
    const route = await browser.newPage();
    const post = async (endpoint, data) => {
      const res = await route.request.post(url + endpoint, {data});
      assert.ok(res.ok(), await res.text());
      return res.json();
    };
    await post('/api/projects',{slug:'alpha',name:'Alpha'});
    const source = await post('/api/messages',{agent:'Codex',project:'alpha',text:'Test',state:'working'});
    await route.goto(url,{waitUntil:'domcontentloaded'});
    await route.click('#viewChat');
    await route.waitForFunction(()=>projectsList.some(p=>p.slug==='alpha'));
    await route.evaluate(source => replyButton(source,'mock').click(),source);
    assert.equal(await route.innerText('#targetLabel'),'Alpha → Codex');
    await route.click('#send');
    await route.locator('#routeResult').filter({hasText:'in Alpha → Codex'}).waitFor({timeout:4000});
    const read = async project => (await (await route.request.get(url+'/api/messages?project='+project)).json()).messages;
    const saved = (await read('alpha')).find(m=>m.recipient==='Codex');
    assert.ok(saved);
    assert.ok(!(await read('shared')).some(m=>m.id===saved.id));
    await route.selectOption('#chatScope','all');
    const proof = route.locator('.message[data-id="'+saved.id+'"] .route-proof');
    await proof.waitFor({timeout:4000});
    assert.equal(await proof.innerText(),'Read unconfirmed');
    await post('/api/messages',{agent:'Codex',project:'alpha',text:'Re #'+saved.id});
    await proof.filter({hasText:'Cited by Codex'}).waitFor({timeout:4000});
    await route.fill('#recipient','');
    await route.fill('#text','@ClaudeCode @Antigravity check');
    assert.match(await route.innerText('#targetLabel'),/ClaudeCode, Antigravity/);
    await route.fill('#text','@Codex @all');
    assert.match(await route.innerText('#targetLabel'),/All agents/);
    await route.evaluate(()=>{
      projectFilter='alpha';
      $('chatScope').value='selected';
      $('chatScope').dispatchEvent(new Event('change'));
    });
    assert.match(await route.innerText('#targetLabel'),/^Alpha →/);
    await route.fill('#text','@Codex check');
    await route.locator('#agentDashboard .card.st-working').filter({hasText:'Codex'}).waitFor({timeout:4000});
    await route.click('#send');
    await route.locator('#routeResult').filter({hasText:'in Alpha → Codex'}).waitFor({timeout:4000});
    assert.ok((await read('alpha')).some(m=>m.text==='@Codex check' && m.recipient==='Codex'));
    await route.evaluate(()=>openThread(workItems[0].id));
    assert.equal(await route.evaluate(()=>composeProject()===workItems[0].project),true);
    await route.close();
    console.log(JSON.stringify({phoneChatY:chat.y,confirmation,initialWidth:initial,draggedWidth:dragged,ariaViolations:violations}));
  } finally {
    try {if(browser)await browser.close()} finally {hub.stdin.end('\n');await ended;fs.rmSync(temp,{recursive:true,force:true,maxRetries:5,retryDelay:200})}
  }
}
test().catch(err=>{console.error(err);process.exitCode=1});
