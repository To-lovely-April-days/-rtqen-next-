// 走查 · 客户门户：打包好的门户照 portal/nginx.conf.template 发出去，每一页点一遍；员工账号从这里登不进去；内容安全策略不碍事也管用。
// 先打包：cd portal && npx pnpm@10 install && npx pnpm@10 build。单独跑，不在默认那几部分里：
//   cd web && node tests/smoke/stack.mjs node tests/smoke/walk.mjs portal
import { spawn } from 'node:child_process';
import { existsSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { ADMIN, open, uniq } from './lib.mjs';

const at = (rel) => fileURLToPath(new URL(rel, import.meta.url));
const API = process.env.SMOKE_API ?? 'http://127.0.0.1:8290';
const PORT = Number(process.env.PORTAL_PORT ?? 8399);
const PORTAL = `http://localhost:${PORT}`;

export default async function run() {
  if (!existsSync(at('../../../portal/dist/index.html'))) throw new Error('门户还没打包');
  const srv = spawn(process.execPath, [at('serve.mjs'), at('../../../portal/nginx.conf.template'), at('../../../portal/dist'), String(PORT), API], { stdio: ['ignore', 'pipe', 'inherit'] });
  await new Promise((ok, no) => { srv.stdout.once('data', ok); srv.once('exit', () => no(new Error('门户没起来'))); });
  try {
    const w = await open('portal');
    const { step, call, settle, shot } = w;
    const admin = await w.session(ADMIN);
    const role = (await call('GET', '/api/roles', { token: admin.token })).find((r) => (r.permissions ?? []).includes('customer.self') && r.permissions.length <= 3);
    const username = 'kh' + uniq(), password = 'Kehu@' + uniq(), customerNo = 'C-' + uniq(), deviceNo = 'DEV-' + uniq();
    await call('POST', '/api/users', { token: admin.token, json: { username, displayName: '王老师', initialPassword: password, roleId: role.id, kind: 'Customer', customerNo } });
    await call('POST', '/api/customer-devices', { token: admin.token, json: { customerNo, deviceNo, model: 'CJF-5L', deliveredAt: '2026-03-01' } });
    const p = await w.fresh();
    w.use(p);
    const home = async () => { await p.goto(PORTAL + '/'); await p.getByText('大家常查').waitFor(); };
    const login = async (u, pw) => {
      await home();
      await p.getByRole('button', { name: '登录查看我的设备' }).click();
      await p.getByPlaceholder('账号').fill(u); await p.getByPlaceholder('口令').fill(pw);
      const [r] = await Promise.all([p.waitForResponse((x) => x.url().endsWith('/api/auth/login')), p.getByRole('button', { name: '登录', exact: true }).click()]);
      return r;
    };
    let no = '';
    await step('首页、查资料', async () => {
      await home(); await shot('home');
      await p.locator('.chip').first().click(); await settle(); await shot('search');
      await p.getByRole('button', { name: '首页' }).click(); await p.getByText('大家常查').waitFor();
    });
    await step('提交报修、凭单号查进度', async () => {
      await p.getByRole('button', { name: '提交报修' }).click();
      await p.getByPlaceholder(/^如：设定 80/).fill('加热不升温');
      await p.getByPlaceholder('手机号或座机').fill('13800001111');
      await p.getByPlaceholder('如 DEV-1007-01').fill(deviceNo);
      const [r] = await Promise.all([p.waitForResponse((x) => x.url().endsWith('/api/portal/tickets')), p.locator('form button.btn').click()]);
      no = (await r.json()).ticketNo;
      await p.getByText(no).first().waitFor(); await shot('ticket');
      await home();
      await p.getByRole('button', { name: '凭单号查询报修进度' }).click();
      await p.getByPlaceholder('如 RT-2026-0001').fill(no);
      await p.locator('form input[inputmode=tel], form input').last().fill('13800001111');
      const [t] = await Promise.all([p.waitForResponse((x) => x.url().includes('/api/portal/tickets/')), p.getByRole('button', { name: '查询进度' }).click()]);
      if (!t.ok()) throw new Error('查进度 ' + t.status());
      await settle(); await shot('track');
      return no;
    });
    await step('管理员账号从门户登不进去', async () => {
      const r = await login(ADMIN.username, ADMIN.password);
      if (r.ok()) throw new Error('登进去了');
      await shot('admin-refused');
      return `${r.status()} ${(await r.json()).message}`;
    });
    await step('客户登录：看到自己的设备', async () => {
      const r = await login(username, password);
      if (!r.ok()) throw new Error('登录 ' + r.status());
      await p.getByText(deviceNo).first().waitFor(); await shot('mine');
    });
    await step('售后重置口令后：先改口令，改完直接看到设备', async () => {
      const id = (await call('GET', '/api/users', { token: admin.token })).find((u) => u.username === username).id;
      const given = 'Shouhou@' + uniq(), mine = 'Gai-hao-le-33';
      await call('POST', `/api/users/${id}/reset-password`, { token: admin.token, json: { newPassword: given } });
      await p.evaluate(() => localStorage.removeItem('ht.portal.token'));
      await login(username, given);
      await p.getByText('改口令', { exact: true }).waitFor(); await shot('change-password');
      await p.reload(); await p.getByRole('button', { name: '我的设备与报修' }).click();   // 没改就刷新：还是回到这一步
      await p.getByText('改口令', { exact: true }).waitFor();
      const fill = async (a, b, c) => { for (const [n, v] of [['现在的口令', a], ['新口令', b], ['再输一次新口令', c]]) await p.getByLabel(n, { exact: true }).fill(v); };
      const go = p.getByRole('button', { name: '改好了，进入' });
      await fill(given, mine, mine + 'x'); await go.click(); await p.getByText('两次输的新口令不一样').waitFor();
      await fill(given, mine, mine);
      const [r] = await Promise.all([p.waitForResponse((x) => x.url().endsWith('/api/auth/change-password')), go.click()]);
      if (!r.ok()) throw new Error('改口令 ' + r.status());
      await p.getByText(deviceNo).first().waitFor(); await shot('after-change');
      await p.getByRole('button', { name: '退出登录' }).click();
      if (!(await login(username, mine)).ok()) throw new Error('新口令登不进去');
      await p.getByText(deviceNo).first().waitFor();
    });
    await step('没放行的接口 404；直接写的脚本不执行', async () => {
      const r = await p.request.get(PORTAL + '/api/users');
      if (r.status() !== 404) throw new Error('/api/users → ' + r.status());
      for (const other of ['me', 'options', 'positions', 'change-password/x', 'logout']) {   // /api/auth 下只放行登录和改口令
        const s = (await p.request.get(`${PORTAL}/api/auth/${other}`)).status();
        if (s !== 404) throw new Error(`/api/auth/${other} → ${s}`);
      }
      const res = await p.goto(PORTAL + '/随便一页');
      if (!res.headers()['content-security-policy']) throw new Error('没有内容安全策略');
      const t = await p.context().newPage();   // 另开一页：这里本来就要引出报错，不算进控制台报错
      await t.goto(PORTAL + '/');
      const ran = await t.evaluate(async () => {
        const d = document.createElement('div'); d.innerHTML = '<img src="/x" onerror="window.ran=1">'; document.body.append(d);
        const s = document.createElement('script'); s.textContent = 'window.ran=2'; document.body.append(s);
        await new Promise((r2) => setTimeout(r2, 500));
        return window.ran ?? 0;
      });
      await t.close();
      if (ran) throw new Error('直接写的脚本跑起来了');
    });
    return await w.done();
  } finally { srv.kill(); }
}
