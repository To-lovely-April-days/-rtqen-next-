// 走查各部分共用的：开浏览器、记控制台报错和没成功的请求、截图、直接调接口摆数据、建账号。
import JSZip from 'jszip';
import XLSX from 'xlsx';
import { chromium } from 'playwright';
import { mkdirSync, writeFileSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';

const here = dirname(fileURLToPath(import.meta.url));
export const BASE = process.env.SMOKE_BASE ?? 'http://localhost:5173';
export const SHOTS = process.env.SMOKE_SHOTS ?? join(here, 'out');
export const ADMIN = { username: process.env.SMOKE_USER ?? 'admin', password: process.env.SMOKE_PASS ?? 'Admin@12345' };

/** 上传用的一个小文件。 */
export const textFile = (name, text) => ({ name, mimeType: 'text/plain', buffer: Buffer.from(text, 'utf8') });
/** 一张小表：rows 是一行一行的格子。 */
export const xlsxFile = (name, rows) => {
  const wb = XLSX.utils.book_new();
  XLSX.utils.book_append_sheet(wb, XLSX.utils.aoa_to_sheet(rows), '表一');
  return { name, mimeType: 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet', buffer: XLSX.write(wb, { type: 'buffer', bookType: 'xlsx' }) };
};
/** 最小的 Word 文件：一段一段的字。 */
export async function docxFile(name, paras) {
  const z = new JSZip();
  z.file('[Content_Types].xml', '<?xml version="1.0" encoding="UTF-8" standalone="yes"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/><Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/></Types>');
  z.file('_rels/.rels', '<?xml version="1.0" encoding="UTF-8" standalone="yes"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/></Relationships>');
  z.file('word/document.xml', `<?xml version="1.0" encoding="UTF-8" standalone="yes"?><w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body>${paras.map((t) => `<w:p><w:r><w:t xml:space="preserve">${t}</w:t></w:r></w:p>`).join('')}</w:body></w:document>`);
  return { name, mimeType: 'application/vnd.openxmlformats-officedocument.wordprocessingml.document', buffer: await z.generateAsync({ type: 'nodebuffer' }) };
}
/** 1×1 的 PNG。 */
export const PNG = Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==', 'base64');
export const uniq = () => Date.now().toString().slice(-7) + Math.random().toString().slice(2, 4);

/** expected：这一部分里本来就该出现的控制台报错（比如故意试坏文件时浏览器说「拦下了」），不算。 */
export async function open(group, { expected } = {}) {
  mkdirSync(SHOTS, { recursive: true });
  const steps = [], consoleErrors = [], failedCalls = [];
  let current = '开始';
  const browser = await chromium.launch();

  function watch(page) {
    page.setDefaultTimeout(8000);
    page.on('dialog', (d) => { void d.accept().catch(() => {}); });
    page.on('console', (m) => {
      if (m.type() !== 'error') return;
      const text = m.text();
      if (expected?.test(text)) return;
      if (text.startsWith('Failed to load resource')) return;   // 没成功的请求下面单独记，不重复
      consoleErrors.push({ step: current, at: page.url().replace(BASE, ''), text: text.slice(0, 500) });
    });
    page.on('pageerror', (e) => consoleErrors.push({ step: current, at: page.url().replace(BASE, ''), text: '页面抛错：' + String(e.stack ?? e.message).slice(0, 600) }));
    page.on('requestfailed', (r) => {
      const why = r.failure()?.errorText ?? '';
      if (why.includes('ERR_ABORTED')) return;   // 换页时浏览器自己取消的
      failedCalls.push({ step: current, method: r.method(), url: r.url().replace(BASE, ''), status: 0, body: why });
    });
    page.on('response', async (r) => {
      if (r.status() < 400) return;
      const row = { step: current, method: r.request().method(), url: r.url().replace(BASE, ''), status: r.status(), sent: (r.request().postData() ?? '').slice(0, 300), body: '' };
      failedCalls.push(row);
      try { row.body = (await r.text()).slice(0, 300); } catch { /* 没有内容 */ }
    });
    return page;
  }

  const api = await browser.newContext();
  /** 直接调接口（摆数据用）。 */
  async function call(method, path, { token, json, multipart, headers: more } = {}) {
    const headers = { ...more, 'X-Terminal-Id': 'walk-' + (token ? token.slice(-6) : 'anon') };
    if (token) headers.Authorization = 'Bearer ' + token;
    const r = await api.request.fetch(BASE + path, { method, headers, data: json, multipart, timeout: 30000 });
    const text = await r.text();
    let body; try { body = JSON.parse(text); } catch { body = text; }
    if (!r.ok()) throw new Error(`${method} ${path} → ${r.status()} ${text.slice(0, 200)}`);
    return body;
  }

  /** 登录好的一页（令牌直接放进浏览器，不走登录页）。第一次用的那几个引导先关掉。 */
  async function session({ username, password }) {
    let login = await call('POST', '/api/auth/login', { json: { username, password } });
    if (login.profile?.mustChangePassword) {
      const next = password + 'x';
      await call('POST', '/api/auth/change-password', { token: login.token, json: { oldPassword: password, newPassword: next } });
      login = await call('POST', '/api/auth/login', { json: { username, password: next } });
    }
    const ctx = await browser.newContext({ viewport: { width: 1440, height: 900 }, locale: 'zh-CN', acceptDownloads: true });
    await ctx.addInitScript(([t, id]) => {
      if (window !== window.top) return;   // 预览网页的沙箱小框里不许碰 localStorage
      localStorage.setItem('ht.token', t);
      if (!localStorage.getItem('ht.terminal')) localStorage.setItem('ht.terminal', 'walk-page');
      localStorage.setItem('ht.guide.later', '1');
      localStorage.setItem('ht.guide.seen', '99');
      localStorage.setItem('ht.tour.menu.' + id, '1');
    }, [login.token, login.profile.id]);
    // 「你最近在做什么」：先存一份空的，就不自己弹
    await call('PUT', '/api/discover/interests', { token: login.token, json: { interests: [] } }).catch(() => {});
    const page = watch(await ctx.newPage());
    return { page, ctx, token: login.token, profile: login.profile };
  }

  /** 没登录的一页。 */
  const fresh = async () => watch(await (await browser.newContext({ viewport: { width: 1440, height: 900 }, locale: 'zh-CN' })).newPage());

  /** 建一个这个角色的账号，返回能登录的账号口令。 */
  async function newUser(adminToken, roleCode, displayName, extra = {}) {
    const roles = await call('GET', '/api/roles', { token: adminToken });
    const role = roles.find((r) => r.code === roleCode);
    const username = 'walk' + uniq(), password = 'Walk@' + uniq();
    const { id } = await call('POST', '/api/users', { token: adminToken, json: { username, displayName, initialPassword: password, roleId: role.id, ...extra } });
    return { id, username, password };
  }

  let front = null;   // 出错时截哪一页
  const use = (page) => { front = page; };
  const shot = async (name, page = front) => { await page.screenshot({ path: join(SHOTS, `${group}-${name}.png`) }); };

  async function step(name, fn) {
    current = name;
    try {
      const note = await fn();
      steps.push({ name, ok: true, note: typeof note === 'string' ? note : '' });
      console.log('  过  ' + name + (typeof note === 'string' ? '：' + note : ''));
    } catch (err) {
      const note = String(err?.message ?? err).split('\n').slice(0, 6).join(' ').slice(0, 400);
      steps.push({ name, ok: false, note });
      console.log('  没过 ' + name + '：' + note);
      try { await shot('没过-' + name.replace(/[^\w\u4e00-\u9fa5]+/g, '-')); } catch { /* 截不了就算了 */ }
    }
  }

  /** 等请求都回来（有轮询的页面等不到「空闲」，最多等这么久）。 */
  const settle = async (page = front, ms = 2500) => { try { await page.waitForLoadState('networkidle', { timeout: ms }); } catch { /* 有轮询 */ } };
  /** 打开一页，等它画出来；整页空白、或停在别的地址上都算没过。 */
  async function go(path, page = front) {
    await page.goto(BASE + path);
    await settle(page);
    const text = (await page.locator('body').innerText()).trim();
    if (text.length < 20) throw new Error(path + ' 是空的');
    const at = new URL(page.url()).pathname;
    if (at !== path.split(/[?#]/)[0]) throw new Error(`打开 ${path} 却到了 ${at}`);
  }
  /** 点一下，并等它引出来的那个请求；返回码不对就算没过。 */
  async function clickFor(locator, method, part, page = front) {
    const [resp] = await Promise.all([
      page.waitForResponse((r) => r.request().method() === method && (part instanceof RegExp ? part.test(r.url()) : r.url().includes(part)), { timeout: 15000 }),
      locator.click(),
    ]);
    if (!resp.ok()) throw new Error(`${method} ${resp.url().replace(BASE, '')} → ${resp.status()} ${(await resp.text()).slice(0, 200)}`);
    return resp;
  }
  /** 页面上红字的报错。 */
  const noError = async (page = front) => {
    const bad = page.getByText(/请求失败（HTTP|没载入|载入失败|读不出来|取不到/);
    if (await bad.count() > 0) throw new Error('页面上有报错：' + (await bad.first().innerText()).slice(0, 120));
  };

  async function done() {
    await browser.close();
    const seen = new Map();
    for (const r of failedCalls) {
      const url = r.url.split('?')[0].replace(/[0-9a-f]{8}-[0-9a-f-]{27}/gi, '{id}');
      const k = `${r.method} ${url} ${r.status}`;
      const e = seen.get(k) ?? { ...r, url, count: 0, steps: [] };
      e.count++; if (!e.steps.includes(r.step)) e.steps.push(r.step);
      seen.set(k, e);
    }
    const calls = [...seen.values()];
    const errs = [...new Map(consoleErrors.map((e) => [e.step + e.text, e])).values()];
    writeFileSync(join(SHOTS, `${group}-result.json`), JSON.stringify({ group, base: BASE, at: new Date().toISOString(), steps, failedCalls: calls, consoleErrors: errs }, null, 2));
    console.log(`\n[${group}] 步骤 ${steps.filter((s) => s.ok).length} / ${steps.length} 过；没成功的请求 ${calls.length} 种；控制台报错 ${errs.length} 种`);
    for (const c of calls) console.log(`  请求 ${c.method} ${c.url} → ${c.status || c.body}${c.count > 1 ? ` ×${c.count}` : ''}（${c.steps.slice(0, 3).join('、')}）${c.status ? c.body.slice(0, 160) : ''}`);
    for (const e of errs) console.log(`  报错 [${e.step}] ${e.at} ${e.text.slice(0, 260)}`);
    return steps.every((s) => s.ok) && errs.length === 0;
  }

  return { step, shot, use, call, session, fresh, newUser, settle, go, clickFor, noError, done };
}
