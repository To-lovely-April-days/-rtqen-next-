// 对着一个真跑着的后端，把门户用到的接口都调一遍，核对返回的字段和 src/api.ts 里的类型一样。
// 会建客户账号、设备、工单和一份公开资料：只对着试验用的后端跑。
//   API=http://127.0.0.1:8290 ADMIN_PASSWORD=… node check-backend.mjs
const API = process.env.API ?? 'http://127.0.0.1:8290';
const ADMIN = process.env.ADMIN_USER ?? 'admin';
const tag = Date.now().toString(36);
let bad = 0;

async function call(method, path, { body, form, token, terminal } = {}) {
  const headers = {};
  if (body !== undefined) headers['Content-Type'] = 'application/json';
  if (token) headers.Authorization = `Bearer ${token}`;
  if (terminal) headers['X-Terminal-Id'] = terminal;
  const r = await fetch(API + path, { method, headers, body: form ?? (body === undefined ? undefined : JSON.stringify(body)) });
  const text = await r.text();
  let json = null;
  try { json = text ? JSON.parse(text) : null; } catch { /* 不是 JSON */ }
  return { status: r.status, json, text };
}
function check(name, ok, detail) {
  if (!ok) bad++;
  console.log(`${ok ? '通过' : '不对'}  ${name}${ok ? '' : `\n      ${JSON.stringify(detail)?.slice(0, 400)}`}`);
}
const has = (o, ...keys) => !!o && keys.every((k) => k in o);
async function must(step, p) {
  const r = await p;
  if (r.status >= 300) { console.error(`准备数据没成（${step}）：${r.status} ${r.text.slice(0, 300)}`); process.exit(2); }
  return r.json;
}

// ── 准备：管理员建客户账号、登记设备、发布一份公开资料 ──
const admin = (await must('管理员登录', call('POST', '/api/auth/login', { body: { username: ADMIN, password: process.env.ADMIN_PASSWORD ?? '' }, terminal: 'check' }))).token;
const as = (o = {}) => ({ token: admin, terminal: 'check', ...o });
const roles = await must('角色', call('GET', '/api/roles', as()));
const role = roles.find((r) => (r.permissions ?? []).includes('customer.self') && (r.permissions ?? []).length <= 3) ?? roles.find((r) => (r.permissions ?? []).includes('customer.self'));
const customerNo = `C-${tag}`, username = `kh_${tag}`, password = `Kehu@${tag}1`, deviceNo = `DEV-${tag}`;
const userId = (await must('建客户账号', call('POST', '/api/users', as({ body: { username, displayName: '某某大学 王老师', initialPassword: password, roleId: role.id, kind: 'Customer', customerNo } })))).id;
await must('登记设备', call('POST', '/api/customer-devices', as({ body: { customerNo, deviceNo, model: 'CJF-5L', deliveredAt: '2026-03-01' } })));

const word = `加热不升温${tag}`;
const kbs = await must('资料库', call('GET', '/api/kbs', as()));
const list = Array.isArray(kbs) ? kbs : kbs.items;
let pub = list.find((k) => k.tier === 'Public');
const src = list.find((k) => k.tier === 'Private') ?? list.find((k) => k.tier !== 'Public');
const form = new FormData();
form.set('file', new Blob([`${word}的排查：先看加热圈有没有通电，再看温控表报什么代码。`], { type: 'text/plain' }), `排查-${tag}.txt`);
form.set('kbId', src.id);
form.set('classification', 'Public');
form.set('title', `CJF 系列故障排查 ${tag}`);
const docId = (await must('上传资料', call('POST', '/api/documents', as({ form })))).docId;
await must('送去读', call('POST', '/api/documents/parse', as({ body: { docIds: [docId] } })));
const wait = async (what, fn) => {
  for (let i = 0; i < 60; i++) { if (await fn()) return; await new Promise((r) => setTimeout(r, 500)); }
  console.error(`等了 30 秒：${what}`); process.exit(2);
};
await wait('资料没读完', async () => {
  await call('POST', '/api/documents/sync', as());
  return (await call('GET', `/api/documents/${docId}`, as())).json?.parseStatus === 'Parsed';
});
const rec = await must('建公开副本', call('POST', '/api/publish', as({ body: { docId } })));
const recId = rec.id ?? rec.recordId;

// ── 1. 查资料（不登录）──
const search = (q) => call('POST', '/api/portal/search', { body: { query: q } });
const seen = (x) => (x.json ?? []).some((h) => h.excerpt.includes(word));   // 以前跑过留下的资料也可能被查到，只认这一次的
check('没确认发布之前查不到', !seen(await search(word)));
await wait('公开副本没读完', async () => {
  await call('POST', '/api/documents/sync', as());
  return (await call('POST', `/api/publish/${recId}/confirm`, as())).status < 300;
});
let r = await search(word);
check('POST /api/portal/search 字段对', r.status === 200 && r.json.length > 0 && has(r.json[0], 'docTitle', 'section', 'pageNo', 'excerpt') && seen(r), r);

// ── 2. 报修、查进度（不登录）──
r = await call('POST', '/api/portal/tickets', { body: { deviceNo, model: null, customerName: '某某大学', contact: '13800001111', description: '加热不升温' } });
check('POST /api/portal/tickets 字段对', r.status === 200 && has(r.json, 'ticketNo', 'createdAt'), r);
const no = r.json?.ticketNo;
r = await call('POST', '/api/portal/tickets', { body: { deviceNo: null, model: null, customerName: null, contact: '123', description: '坏了' } });
check('电话太短：出错带 code 和 message', r.status === 422 && has(r.json, 'code', 'message'), r);
r = await call('GET', `/api/portal/tickets/${encodeURIComponent(no)}?contact=13800001111`);
check('GET /api/portal/tickets/{单号} 字段对', r.status === 200 && has(r.json, 'ticketNo', 'status', 'deviceNo', 'createdAt', 'nodes') && has(r.json.nodes[0], 'at', 'status', 'message') && typeof r.json.nodes[0].at === 'string', r);
r = await call('GET', `/api/portal/tickets/${encodeURIComponent(no)}?contact=13900000000`);
check('电话对不上：404，一句话', r.status === 404 && has(r.json, 'code', 'message'), r);

// ── 3. 登录后（请求头照 api.ts：令牌 + 终端编号）──
const terminal = `portal-${tag}`;
r = await call('POST', '/api/auth/login', { body: { username, password: '错的', terminalName: '客户门户' }, terminal });
check('口令不对：401，带 message', r.status === 401 && has(r.json, 'code', 'message'), r);
r = await call('POST', '/api/auth/login', { body: { username, password, terminalName: '客户门户' }, terminal });
check('POST /api/auth/login 给令牌', r.status === 200 && has(r.json, 'token'), r);
const token = r.json?.token;
r = await call('GET', '/api/customer/my-devices', { token, terminal });
check('GET /api/customer/my-devices 字段对', r.status === 200 && r.json.length === 1 && has(r.json[0], 'id', 'customerNo', 'deviceNo', 'model', 'projectNo', 'deliveredAt', 'deliveryStatus') && r.json[0].deliveredAt === '2026-03-01', r);
r = await call('GET', '/api/customer/tickets', { token, terminal });
check('GET /api/customer/tickets 字段对（报修自动挂到这个客户名下）', r.status === 200 && r.json[0]?.ticketNo === no && has(r.json[0], 'id', 'deviceNo', 'description', 'status', 'trail', 'createdAt', 'updatedAt') && has(r.json[0].trail[0], 'at', 'by', 'status', 'note', 'forCustomer'), r);
r = await call('GET', '/api/customer/my-devices', { terminal });
check('没登录看设备：401', r.status === 401 && has(r.json, 'code', 'message'), r);

// ── 4. 售后处理后，客户看得到的只有写给他的 ──
const seller = roles.find((x) => (x.permissions ?? []).includes('ticket.handle'));
await must('建售后账号', call('POST', '/api/users', as({ body: { username: `sh_${tag}`, displayName: '售后小李', initialPassword: password, roleId: seller.id } })));
const staff = { token: (await must('售后登录', call('POST', '/api/auth/login', { body: { username: `sh_${tag}`, password }, terminal: 'check2' }))).token, terminal: 'check2' };
const ticket = (await must('工单清单', call('GET', '/api/tickets', staff))).find((t) => t.ticketNo === no);
for (const body of [{ status: 'InProgress', note: '内部：怀疑是固态继电器', forCustomer: false }, { status: 'InProgress', note: '工程师明天上门', forCustomer: true }]) {
  await must('改工单状态', call('POST', `/api/tickets/${ticket.id}/status`, { ...staff, body }));
}
r = await call('GET', `/api/portal/tickets/${encodeURIComponent(no)}?contact=13800001111`);
check('凭单号查：内部记录不透出，写给客户的看得到', r.text.includes('工程师明天上门') && !r.text.includes('固态继电器'), r);
r = await call('GET', '/api/customer/tickets', { token, terminal });
console.log(`说明  登录后的「我的报修」里${r.text.includes('固态继电器') ? '返回了内部记录（页面不显示，但浏览器收得到）' : '没有内部记录'}`);

// ── 5. 售后重置口令以后：先改口令，改完才看得了设备 ──
await must('重置口令', call('POST', `/api/users/${userId}/reset-password`, as({ body: { newPassword: `Xin@${tag}22` } })));
r = await call('POST', '/api/auth/login', { body: { username, password: `Xin@${tag}22`, terminalName: '客户门户' }, terminal });
check('重置后登录：告诉页面要先改口令', r.status === 200 && r.json?.profile?.mustChangePassword === true, r);
const again = r.json?.token;
r = await call('GET', '/api/customer/my-devices', { token: again, terminal });
check('没改之前看设备：403 PASSWORD_CHANGE_REQUIRED', r.status === 403 && r.json?.code === 'PASSWORD_CHANGE_REQUIRED', r);
const change = (oldPassword, newPassword) => call('POST', '/api/auth/change-password', { body: { oldPassword, newPassword }, token: again, terminal });
r = await change(`Xin@${tag}22`, '1234567');
check('新口令太短：422，带 message', r.status === 422 && has(r.json, 'code', 'message'), r);
r = await change(`Xin@${tag}22`, 'Gai-hao-le-33');
check('POST /api/auth/change-password 改成', r.status === 200 && r.json?.mustChangePassword === false, r);
r = await call('GET', '/api/customer/my-devices', { token: again, terminal });
check('改完不用重新登录，直接看得到设备', r.status === 200 && r.json.length === 1, r);

console.log(bad ? `\n${bad} 项不对` : '\n全部通过');
process.exit(bad ? 1 : 0);
