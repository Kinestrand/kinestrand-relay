// SPDX-License-Identifier: LicenseRef-AGPL-3.0-with-Commons-Clause
// Optional Playwright regression. Only the temporary user profile is writable.
const assert = require('node:assert/strict');
const fs = require('node:fs'), path = require('node:path'), os = require('node:os');
const {spawn} = require('node:child_process');
const {once} = require('node:events');
const {chromium} = require('playwright');
async function test() {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(),'relay-skills-'));
  const env = Object.fromEntries(Object.entries(process.env).filter(([k])=>! /^(AGENT_CHAT_|KINESTRAND_RELAY_|AGENTWIKI_HOME$)/i.test(k)));
  env.HOME = env.USERPROFILE = tmp;
  env.KINESTRAND_RELAY_SKILL_LIBRARY = '';
  for(const name of ['server.py','relay_skills.py','mcp_server.py','index.html','assets'])
    fs.cpSync(path.join(__dirname,name),path.join(tmp,name),{recursive:true});
  const skill = a => path.join(tmp,'.'+a,'skills','demo','SKILL.md');
  fs.mkdirSync(path.dirname(skill('claude')),{recursive:true});
  fs.mkdirSync(path.join(tmp,'.codex'));
  fs.writeFileSync(skill('claude'),'Demo');
  const code = "import server,mcp_server as m,sys,threading,pathlib,relay_skills as s; assert pathlib.Path.home()==pathlib.Path.cwd(); server.init_db(); h=server.FastThreadingHTTPServer(('127.0.0.1',0),server.Handler); threading.Thread(target=h.serve_forever,daemon=True).start(); m.AGENT_NAME='Claude'; m.HUB_PORT=h.server_port; m.dispatch('tools/call',{'name':'report_loaded_skills','arguments':{'skills':['demo']}}); assert s.REPORTS; print(h.server_port,flush=True); sys.stdin.readline(); h.shutdown(); h.server_close()";
  const hub=spawn('python',['-u','-c',code],{cwd:tmp,env,stdio:['pipe','pipe','inherit']});
  const ended=once(hub,'exit');
  let browser;
  try {
    const port=await Promise.race([once(hub.stdout,'data').then(([v])=>Number(v)),ended.then(()=>{throw Error('Hub stopped')})]);
    const url='http://127.0.0.1:'+port;
    assert.equal((await fetch(url+'/api/skills',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'})).status,403);
    assert.equal((await fetch(url+'/api/skills',{headers:{'X-Forwarded-For':'example'}})).status,403);
    browser=await chromium.launch(process.env.RELAY_CHROME ? {executablePath:process.env.RELAY_CHROME} : {});
    const page=await browser.newPage();
    page.setDefaultTimeout(6000);
    page.on('pageerror',e=>console.error(e));
    page.on('dialog',d=>d.accept());
    await page.goto(url);
    assert.equal(await page.locator('#settings #openSkills').count(),0);
    await page.click('#openSkills');
    await page.fill('#skillQuery','demo');
    const click = name => page.getByRole('button',{name,exact:true}).click();
    const done = text => page.locator('#skillStatus').filter({hasText:text}).waitFor();
    const add = async () => {
      await page.getByLabel('Assign to').selectOption('Codex');
      await click('Add');
      await done('added to Codex');
      assert.equal(fs.readFileSync(skill('codex'),'utf8'),'Demo');
    };
    await add();
    await click('Remove from Claude Code');
    await done('archived');
    assert(!fs.existsSync(skill('claude')) && fs.existsSync(skill('codex')));
    await page.getByLabel('Assign to').selectOption('Claude Code');
    await click('Add');
    await done('added to Claude Code');
    await click('Remove from all');
    await page.locator('#skillFilter').selectOption('*');
    await page.locator('#skillDetail').getByText('demo',{exact:true}).waitFor();
    assert(!fs.existsSync(skill('codex')) && !fs.existsSync(skill('claude')));
    await add();
    await page.locator('#skillFilter').selectOption('');
    await click('Remove from Codex');
    await done('archived');
    await page.getByLabel('Assign to').selectOption('*');
    await click('Add');
    await done('added to ');
    assert(fs.existsSync(skill('codex')) && fs.existsSync(skill('claude')));
    await page.setViewportSize({width:390,height:844});
    await page.selectOption('#skillView','loaded');
    await page.locator('#skillDetail').getByText('Claude',{exact:true}).waitFor();
    assert(await page.locator('#skillPanel').evaluate(el=>el.scrollWidth<=el.clientWidth));
    console.log('Skills browser flow passed');
  } finally {
    if(browser) await browser.close();
    hub.stdin.end();
    await ended;
    fs.rmSync(tmp,{recursive:true,force:true});
  }
}
test().catch(e=>{console.error(e);process.exitCode=1});
