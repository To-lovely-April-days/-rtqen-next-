// 走查 · 真的客户端里打开真的界面，助手在这台电脑上干活：登录、第一次下载、选文件夹、查资料不问、跑命令和写文件先问、
// 断线、普通浏览器里打开同一条对话。和 walk-local 不一样，这里什么都不假（只有模型是假的）。
// 不单独跑：由 client/tools/check-local.py 起好整套以后叫它（要的几个环境变量也由它给）。
import { existsSync, readFileSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';
import { BASE, open } from './lib.mjs';

const { CLIENT_KEY, LAN_BASE, WORK, CUT_FILE, LOCAL_USER, LOCAL_PASS } = process.env;
const must = (ok, what) => { if (!ok) throw new Error(what); };
const use = (...calls) => `做【${JSON.stringify(calls)}】`;

export default async function run() {
  // 线断、被别处登录顶掉时，页面上本来就会有 401 / 409
  const w = await open('client', { expected: /401|409/ });
  const { step, shot } = w;
  const quiet = (p) => p.context().addInitScript(() => {   // 第一次用的几个引导先关掉
    if (window !== window.top) return;
    localStorage.setItem('ht.guide.later', '1'); localStorage.setItem('ht.guide.seen', '99');
  });
  /** 登录以后可能弹出来的引导、「最近在做什么」：先记成看过。 */
  const settleIn = async (p, base) => {
    await p.waitForFunction(() => !!localStorage.getItem('ht.token'));
    await p.evaluate(async () => {
      const h = { Authorization: 'Bearer ' + localStorage.getItem('ht.token'), 'X-Terminal-Id': localStorage.getItem('ht.terminal'), 'Content-Type': 'application/json' };
      const me = await (await fetch('/api/auth/me', { headers: h })).json();
      localStorage.setItem('ht.tour.menu.' + me.id, '1');
      await fetch('/api/discover/interests', { method: 'PUT', headers: h, body: '{"interests":[]}' });
    });
    await p.goto(base + '/chat');
    await p.locator('textarea.composer-input').first().waitFor({ timeout: 15000 });
    await p.waitForTimeout(900);      // 等开屏动画过去，截图才干净
  };
  const p = await w.fresh();
  await quiet(p);
  w.use(p);
  const input = p.locator('textarea.composer-input').first();
  const chip = p.locator('.lc-chip'), bar = p.locator('.lc-bar'), card = p.locator('.lc-ask:not(.done)');
  const say = async (text) => { await input.fill(text); await p.locator('.composer-send').first().click(); };
  const idle = () => p.locator('.composer-stop').waitFor({ state: 'detached', timeout: 20000 });
  const click = async (name) => { const b = card.getByRole('button', { name }); await b.waitFor(); await p.waitForTimeout(750); await b.click(); };
  const file = (name) => join(WORK, name);

  await step('在客户端里登录，进到真的界面', async () => {
    await p.goto(`${BASE}/__rtqen/start?k=${encodeURIComponent(CLIENT_KEY)}`);
    await p.getByPlaceholder('请输入账号').fill(LOCAL_USER);
    await p.getByPlaceholder('请输入口令').fill(LOCAL_PASS);
    await p.getByRole('button', { name: '登录', exact: true }).click();
    await settleIn(p, BASE);
  });
  await step('第一次用：说明、从公司服务器下载、连上、选文件夹', async () => {
    await p.locator('.pm-btn').first().click();
    await p.locator('.pm-local').click();
    await p.getByText('不加密').waitFor();
    await p.getByRole('button', { name: '打开', exact: true }).click();
    await bar.getByText(/第一次用要下载约 \d+ MB/).waitFor(); await p.waitForTimeout(1200); await shot('need-download');
    await input.fill('先发一句'); await input.press('Enter');
    must(await p.locator('.chat-assistant').count() === 0, '没下好就发出去了');
    await input.fill('');
    await bar.getByRole('button', { name: '下载' }).click();
    await bar.getByRole('button', { name: '选文件夹' }).waitFor({ timeout: 40000 }); await shot('no-folder');
    await bar.getByRole('button', { name: '选文件夹' }).click();
    await chip.getByText('工作文件夹').waitFor(); await bar.waitFor({ state: 'detached' }); await shot('ready');
  });
  await step('查公司资料：不问，直接查', async () => {
    await say(use(['search_knowledge', { query: '高压釜 密封 垫片' }]));
    await p.getByText('做完了。').first().waitFor({ timeout: 20000 }); await idle();
    must(await p.locator('.lc-ask').count() === 0, '查资料也问了'); await shot('kb');
  });
  await step('跑命令：先问，同意才跑', async () => {
    await say(use(['shell', { command: 'echo 界面上同意的 > 界面.txt' }]));
    await card.getByText('echo 界面上同意的 > 界面.txt').waitFor({ timeout: 20000 });
    must(!existsSync(file('界面.txt')), '没同意就跑了'); await p.waitForTimeout(750); await shot('ask-shell');
    await click('允许这一次');
    await p.getByText('你允许了这一次').waitFor(); await idle();
    must(readFileSync(file('界面.txt'), 'utf8') === '界面上同意的\n', '没有跑');
  });
  await step('写文件：不允许就没有写', async () => {
    await say(use(['write', { path: file('不该有.md'), content: '# 不该有\n' }]));
    await card.getByText('# 不该有').waitFor({ timeout: 20000 }); await p.waitForTimeout(750); await shot('ask-write');
    await click('这次不允许'); await idle();
    must(!existsSync(file('不该有.md')), '不允许还是写了');
  });
  await step('命令跑到一半断线：写明断开，连回来以后接着做', async () => {
    await say(use(['shell', { command: 'touch 开始了; sleep 6; touch 不该做完' }]));
    await card.waitFor({ timeout: 20000 }); await click('允许这一次');
    for (let i = 0; i < 100 && !existsSync(file('开始了')); i++) await p.waitForTimeout(100);
    must(existsSync(file('开始了')), '命令没有开始');
    writeFileSync(CUT_FILE, '');
    await p.getByText('和你的电脑断开了，做到这里为止。连上以后可以接着做。').first().waitFor({ timeout: 15000 }); await shot('link-lost');
    const more = p.getByRole('button', { name: '接着做' });
    await p.waitForFunction(() => [...document.querySelectorAll('button')].some((b) => b.textContent.includes('接着做') && !b.disabled), null, { timeout: 20000 });
    await more.click(); await p.getByText('你好。').last().waitFor({ timeout: 20000 }); await idle(); await shot('link-back');
    must(await p.locator('.lc-ask:not(.done)').count() === 0, '接着做时又出了旧卡');
  });
  await step('刷新页面：对话还在，仍在这台电脑上', async () => {
    await p.goto(BASE + '/chat'); await p.locator('.tk-row').first().click();
    await p.getByText('你允许了这一次').first().waitFor(); await chip.getByText('工作文件夹').waitFor(); await shot('reopened');
    must(await bar.count() === 0, '连着却有提示');
  });
  await step('普通浏览器里打开同一条对话：看得到，发不了，写明在哪台电脑', async () => {
    const b = await w.fresh();
    await quiet(b);
    w.use(b);
    await b.goto(LAN_BASE + '/login');
    await b.locator('input').first().fill(LOCAL_USER); await b.locator('input[type=password]').first().fill(LOCAL_PASS);
    await b.locator('input[type=password]').first().press('Enter');
    await settleIn(b, LAN_BASE);
    await b.locator('.pm-btn').first().click();
    must(await b.locator('.pm-local').count() === 0, '浏览器里也有开关'); await b.keyboard.press('Escape');
    await b.locator('.tk-row').first().click();
    await b.getByText('你允许了这一次').first().waitFor();
    await b.locator('.lc-bar').getByText(/这条对话在「.+」上，请在那台电脑的 RTQEN 里接着问/).waitFor();
    await b.locator('textarea.composer-input').first().fill('在这里接着问');
    must(await b.locator('.composer-send').first().isDisabled(), '浏览器里还能发'); await shot('plain-browser');
  });
  must(!existsSync(file('不该做完')), '断线以后命令还在跑，或者连回来又自己跑了一遍');
  return w.done();
}
