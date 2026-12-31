// 冒烟：用无头浏览器把主要的几步真的点一遍，记下控制台报错和没成功的请求，并截图。
//
// 先把后端（8290）和界面开发服务（5173）起好，再跑：
//   cd web && node tests/smoke/smoke.mjs
// 或者整套现起现关：cd web && node tests/smoke/stack.mjs node tests/smoke/smoke.mjs
// 每一页都点一遍的走查在 walk.mjs。
// 可改的环境变量：
//   SMOKE_BASE   界面地址，默认 http://localhost:5173
//   SMOKE_SHOTS  截图和结果放哪，默认 tests/smoke/out
//   SMOKE_USER / SMOKE_PASS  管理员账号，默认 admin / Admin@12345（本机第一次启动时建的那个）
//   SMOKE_ASK    发给助手的那句话，默认「你好」
//   SMOKE_ANSWER 等到回答里出现这段字才算答完，默认「我是假模型」（spike/goose/fake_model.py 的回答）
//
// 第一次用要装浏览器：npx playwright install chromium
import { chromium } from 'playwright';
import { mkdirSync, writeFileSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';

const here = dirname(fileURLToPath(import.meta.url));
const BASE = process.env.SMOKE_BASE ?? 'http://localhost:5173';
const SHOTS = process.env.SMOKE_SHOTS ?? join(here, 'out');
const USER = process.env.SMOKE_USER ?? 'admin';
const PASS = process.env.SMOKE_PASS ?? 'Admin@12345';
const ASK = process.env.SMOKE_ASK ?? '你好';
const ANSWER = process.env.SMOKE_ANSWER ?? '我是假模型';
mkdirSync(SHOTS, { recursive: true });

const steps = [];            // 每一步：{ name, ok, note }
const consoleErrors = [];    // { step, text }
const failedCalls = [];      // { step, method, url, status, body }
let current = '开始';

const browser = await chromium.launch();
const ctx = await browser.newContext({ viewport: { width: 1440, height: 900 }, locale: 'zh-CN' });
const page = await ctx.newPage();

page.on('console', (m) => { if (m.type() === 'error') consoleErrors.push({ step: current, text: m.text().slice(0, 400) }); });
page.on('pageerror', (e) => consoleErrors.push({ step: current, text: '页面抛错：' + String(e.message).slice(0, 400) }));
page.on('requestfailed', (r) => {
  const why = r.failure()?.errorText ?? '';
  if (why.includes('ERR_ABORTED')) return;   // 换页时浏览器自己取消的
  failedCalls.push({ step: current, method: r.method(), url: r.url().replace(BASE, ''), status: 0, body: why });
});
page.on('response', async (r) => {
  if (r.status() < 400) return;
  let body = '';
  try { body = (await r.text()).slice(0, 200); } catch { /* 没有内容 */ }
  failedCalls.push({ step: current, method: r.request().method(), url: r.url().replace(BASE, ''), status: r.status(), body });
});

const shot = (name) => page.screenshot({ path: join(SHOTS, name + '.png') });

async function step(name, fn) {
  current = name;
  try {
    const note = await fn();
    steps.push({ name, ok: true, note: note ?? '' });
    console.log('  过  ' + name + (note ? '：' + note : ''));
  } catch (err) {
    steps.push({ name, ok: false, note: String(err?.message ?? err).split('\n')[0].slice(0, 300) });
    console.log('  没过 ' + name + '：' + steps[steps.length - 1].note);
    try { await shot('没过-' + name.replace(/[^\w\u4e00-\u9fa5]+/g, '-')); } catch { /* 截不了就算了 */ }
  }
}

/** 等页面上的请求都回来（最多等 4 秒，轮询的页面等不到「空闲」也不算错）。 */
const settle = async () => { try { await page.waitForLoadState('networkidle', { timeout: 4000 }); } catch { /* 有轮询 */ } };

/** 直接调接口（摆数据用）。 */
async function call(method, path, { token, json, multipart } = {}) {
  const headers = { 'X-Terminal-Id': 'smoke-' + (token ? token.slice(-6) : 'anon') };
  if (token) headers.Authorization = 'Bearer ' + token;
  const r = await ctx.request.fetch(BASE + path, { method, headers, data: json, multipart });
  const text = await r.text();
  let body; try { body = JSON.parse(text); } catch { body = text; }
  if (!r.ok()) throw new Error(`${method} ${path} → ${r.status()} ${text.slice(0, 200)}`);
  return body;
}

console.log('冒烟：' + BASE);

await step('登录', async () => {
  await page.goto(BASE + '/login');
  await page.locator('input[name=username]').waitFor();
  await shot('01-login');
  await page.fill('input[name=username]', USER);
  await page.fill('input[name=password]', PASS);
  await page.click('button[type=submit]');
  // 这个账号在别处还登录着时，会先停在一句「另一处已被终止」的提示上，点「进入工作台」才进去
  const enter = page.getByRole('button', { name: '进入工作台' });
  await Promise.race([
    page.waitForURL((u) => !u.pathname.startsWith('/login'), { timeout: 15000 }),
    enter.waitFor({ timeout: 15000 }).then(() => enter.click()),
  ]);
  await page.waitForURL((u) => !u.pathname.startsWith('/login'), { timeout: 15000 });
  await settle();
  await shot('02-after-login');
  return '进到 ' + new URL(page.url()).pathname;
});

const adminToken = await page.evaluate(() => localStorage.getItem('ht.token'));

await step('对话：发一句话，等流式回答', async () => {
  await page.goto(BASE + '/chat');
  const input = page.locator('textarea.composer-input').first();
  await input.waitFor({ timeout: 15000 });
  await settle();
  // 第一次进首页会弹「先认识一下上面的菜单」（等开场动画放完才出来）和「你最近在做什么」，挡着输入框。
  // 菜单指引盖在上面，先跳过它；以前跳过了的就不会出来，等一会儿没有就往下走
  for (const name of ['菜单指引', '你最近在做什么？']) {
    const dlg = page.getByRole('dialog', { name });
    await dlg.waitFor({ timeout: 12000 }).then(() => dlg.getByRole('button', { name: '跳过' }).click()).catch(() => {});
  }
  await shot('03-chat-home');
  await input.fill(ASK);
  await page.locator('.composer-send').first().click();
  await page.getByText(ANSWER).first().waitFor({ timeout: 90000 });
  // 等「停止」按钮消失 = 这一轮结束了
  await page.locator('.composer-stop').waitFor({ state: 'detached', timeout: 30000 }).catch(() => {});
  await settle();
  await shot('04-chat-answer');
  return '回答里出现了「' + ANSWER + '」';
});

await step('对话：历史里能再打开', async () => {
  const rows = await call('GET', '/api/qa-sessions', { token: adminToken });
  if (!Array.isArray(rows) || rows.length === 0) throw new Error('会话清单是空的');
  await call('GET', `/api/qa-sessions/${rows[0].id}/timeline`, { token: adminToken });
  return `会话 ${rows.length} 条，第一条的记录能取回`;
});

const fileName = `冒烟-${Date.now()}.txt`;
await step('资料管理：用简化后的窗口上传一个 txt', async () => {
  await page.goto(BASE + '/admin/corpus');
  await page.getByRole('button', { name: '批量上传' }).click();
  await page.getByText('放进哪些资料库').waitFor();
  await shot('05-upload-modal-empty');
  // 老的那几项不应该再出现
  for (const gone of ['客户名称', '年份', '设备类型', '文档类别', '项目编号', '切分策略']) {
    if (await page.getByText(gone, { exact: false }).count() > 0 && await page.locator('form').getByText(gone).count() > 0) throw new Error('窗口里还有「' + gone + '」');
  }
  await page.locator('form input[type=file]').setInputFiles({
    name: fileName, mimeType: 'text/plain',
    buffer: Buffer.from('高压反应釜的密封：常用金属缠绕垫片，升压前先做气密试验。\n\n这是冒烟测试传的文件。', 'utf8'),
  });
  await page.locator('.kbms-box').click();
  await page.locator('.kbms-opt:not([disabled])').first().click();
  await page.keyboard.press('Escape');
  await shot('06-upload-modal-filled');
  // 密级默认值要等服务器给：先等它出来，再和服务器说的对一下（系统设置里的「上传默认密级」）
  await page.waitForFunction(() => document.querySelector('form select')?.value, null, { timeout: 10000 });
  const level = await page.locator('form select').first().inputValue();
  const want = (await call('GET', '/api/my-files/context', { token: adminToken })).defaultClassification;
  if (level !== want) throw new Error(`窗口里默认密级是 ${level}，服务器配的默认是 ${want}`);
  const [resp] = await Promise.all([
    page.waitForResponse((r) => r.url().endsWith('/api/documents') && r.request().method() === 'POST', { timeout: 20000 }),
    page.getByRole('button', { name: '上传', exact: true }).click(),
  ]);
  if (!resp.ok()) throw new Error('上传返回 ' + resp.status() + ' ' + (await resp.text()).slice(0, 200));
  await page.getByText('放进哪些资料库').waitFor({ state: 'detached', timeout: 10000 });
  await page.getByText(fileName.replace(/\.txt$/, ''), { exact: false }).first().waitFor({ timeout: 10000 });
  await settle();
  await shot('07-documents-list');
  return `密级默认「${level}」，传上去了，列表里看得到`;
});

await step('资料夹：上传窗口只有资料库、密级和谁能查到', async () => {
  await page.goto(BASE + '/files');
  await settle();
  const c = await call('GET', '/api/my-files/context', { token: adminToken });
  const driveFile = `冒烟资料夹-${Date.now()}.txt`;
  await page.locator('input[type=file][multiple]').first().setInputFiles({
    name: driveFile, mimeType: 'text/plain', buffer: Buffer.from('资料夹里传的冒烟文件。', 'utf8'),
  });
  const dlg = page.getByRole('dialog', { name: '上传 1 个文件' });
  await dlg.waitFor({ timeout: 10000 });
  await page.waitForFunction(() => document.querySelector('[role=dialog] select[aria-label="密级"]')?.value, null, { timeout: 10000 });
  await shot('07b-drive-upload-dialog');
  const text = await dlg.innerText();
  for (const gone of ['资料类型', '客户']) if (text.includes(gone)) throw new Error('窗口里还有「' + gone + '」');
  const kb = await dlg.getByLabel('放进哪个资料库').inputValue();
  const level = await dlg.getByLabel('密级').inputValue();
  if (level !== c.defaultClassification) throw new Error(`默认密级是 ${level}，服务器配的默认是 ${c.defaultClassification}`);
  const patches = [];
  const onReq = (r) => { if (r.method() === 'PATCH' && r.url().includes('/api/drive/files/')) patches.push(r.url()); };
  page.on('request', onReq);
  const [resp] = await Promise.all([
    page.waitForResponse((r) => r.url().endsWith('/api/drive/files') && r.request().method() === 'POST', { timeout: 20000 }),
    dlg.getByRole('button', { name: /上传 1 个文件/ }).click(),
  ]);
  if (!resp.ok()) throw new Error('上传返回 ' + resp.status() + ' ' + (await resp.text()).slice(0, 200));
  const row = await resp.json();
  await page.getByText(driveFile, { exact: false }).first().waitFor({ timeout: 10000 });
  await settle();
  page.off('request', onReq);
  if (patches.length) throw new Error('传完又去改了文件信息：' + patches.join('、'));
  if (row.classification !== level) throw new Error(`存下来的密级是 ${row.classification}，窗口里选的是 ${level}`);
  await shot('07c-drive-uploaded');
  return `资料库 ${c.kbs.find((k) => k.id === kb)?.name ?? kb}，密级 ${level}，传上去了，传完没有再改文件信息`;
});

await step('资料管理：员工上传（接口）→ 管理员在界面上通过', async () => {
  const roles = await call('GET', '/api/roles', { token: adminToken });
  const role = roles.find((r) => r.code === 'presales') ?? roles.find((r) => r.code !== 'admin');
  const username = 'smoke' + Date.now().toString().slice(-7);
  const password = 'Smoke@' + Date.now().toString().slice(-8);
  await call('POST', '/api/users', { token: adminToken, json: { username, displayName: '冒烟员工', initialPassword: password, roleId: role.id } });
  let login = await call('POST', '/api/auth/login', { json: { username, password } });
  if (login.profile?.mustChangePassword) {
    const next = password + 'x';
    await call('POST', '/api/auth/change-password', { token: login.token, json: { currentPassword: password, newPassword: next } });
    login = await call('POST', '/api/auth/login', { json: { username, password: next } });
  }
  const c = await call('GET', '/api/my-files/context', { token: login.token });
  if (!c.kbs?.length) throw new Error('员工没有可选的资料库');
  // 和上传窗口发的一样：file、kbIds、classification
  const staffFile = `冒烟员工-${Date.now()}.txt`;
  const up = await call('POST', '/api/my-files', {
    token: login.token,
    multipart: { file: { name: staffFile, mimeType: 'text/plain', buffer: Buffer.from('员工传的冒烟文件。', 'utf8') }, kbIds: c.kbs[0].id, classification: c.defaultClassification ?? 'Internal' },
  });
  if (up.review !== 'Pending') return `员工上传后状态是 ${up.review}（不用审）`;
  await page.goto(BASE + '/admin/corpus?tab=review');
  const row = page.getByText(staffFile.replace(/\.txt$/, ''), { exact: false }).first();
  await row.waitFor({ timeout: 10000 });
  await settle();
  await shot('08-review-pending');
  await page.getByRole('button', { name: '通过并解析' }).first().click().catch(async () => { await page.getByRole('button', { name: '通过', exact: true }).first().click(); });
  await page.getByText(/已通过 \d+ 份/).first().waitFor({ timeout: 10000 });
  await settle();
  await shot('09-review-approved');
  const mine = await call('GET', '/api/my-files', { token: login.token });
  const got = (Array.isArray(mine) ? mine : mine.rows ?? []).find((d) => d.id === up.docId);
  return `默认密级 ${c.defaultClassification}，交给 ${c.approverName ?? '管理员'} 审；通过后状态 ${got?.review ?? '（没查到）'}`;
});

/** 只是打开看看：等它画出来，截图。 */
const visit = (name, path, file, after) => step(name, async () => {
  await page.goto(BASE + path);
  await settle();
  if (after) await after();
  await shot(file);
  const text = (await page.locator('body').innerText()).trim();
  if (text.length < 20) throw new Error('页面是空的');
});

await visit('后台首页', '/admin', '10-admin-home');
await visit('用户：账号', '/admin/users', '11-users-accounts');
for (const [label, file] of [['角色与功能权限', '12-users-roles'], ['组织架构', '13-users-org'], ['职位', '14-users-positions'], ['注册申请', '15-users-signups']]) {
  await step('用户：' + label, async () => {
    const tab = page.getByRole('tab', { name: new RegExp(label) }).first();
    await tab.click();
    await settle();
    await shot(file);
  });
}
await visit('知识库', '/admin/kbs', '16-kbs');
await visit('系统设置', '/admin/settings', '17-settings');
await visit('统计和操作记录', '/admin/audit', '18-audit');
await visit('个人资料', '/profile', '19-profile');
await visit('资料夹', '/files', '20-files');
await visit('审批', '/approvals', '21-approvals');

await step('去掉的入口不再留死链', async () => {
  for (const path of ['/generate', '/contract', '/admin/templates']) {
    await page.goto(BASE + path);
    await settle();
    const at = new URL(page.url()).pathname;
    if (at === path) throw new Error(path + ' 还能打开');
  }
  await page.goto(BASE + '/admin');
  await settle();
  const links = await page.locator('a[href]').evaluateAll((as) => as.map((a) => a.getAttribute('href')));
  const bad = links.filter((h) => h === '/generate' || h === '/contract' || h === '/admin/templates');
  if (bad.length) throw new Error('菜单里还有 ' + bad.join('、'));
  return '/generate、/contract、/admin/templates 都回到了首页，菜单里也没有';
});

await browser.close();

// ── 汇总 ────────────────────────────────────────────
const uniq = (rows, key) => { const seen = new Map(); for (const r of rows) { const k = key(r); seen.set(k, { ...r, count: (seen.get(k)?.count ?? 0) + 1 }); } return [...seen.values()]; };
const calls = uniq(failedCalls, (r) => `${r.step}|${r.method}|${r.url.split('?')[0]}|${r.status}`);
const errors = uniq(consoleErrors, (r) => `${r.step}|${r.text}`);
const result = { base: BASE, at: new Date().toISOString(), steps, failedCalls: calls, consoleErrors: errors };
writeFileSync(join(SHOTS, 'result.json'), JSON.stringify(result, null, 2));

console.log(`\n步骤：${steps.filter((s) => s.ok).length} / ${steps.length} 过`);
console.log(`没成功的请求：${calls.length} 种`);
for (const c of calls) console.log(`  [${c.step}] ${c.method} ${c.url.split('?')[0]} → ${c.status || c.body}${c.count > 1 ? ` ×${c.count}` : ''}`);
console.log(`控制台报错：${errors.length} 种`);
for (const e of errors.slice(0, 30)) console.log(`  [${e.step}] ${e.text.slice(0, 160)}`);
console.log('截图和 result.json 在 ' + SHOTS);
process.exit(steps.every((s) => s.ok) ? 0 : 1);
