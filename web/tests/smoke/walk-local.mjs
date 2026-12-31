// 走查 · 助手在这台电脑上干活。客户端的本机地址（/__rtqen/…）和对话的流都是假的，后端是真的；没有真的客户端、真的 goose。
//   SMOKE_SHOTS=… node tests/smoke/stack.mjs node tests/smoke/walk.mjs local
import { ADMIN, open } from './lib.mjs';

const MB = 1048576;
const DEV = 'dev-1', NAME = 'ZHANG-PC';
const SID = '11111111-1111-4111-8111-111111111111', SID2 = '22222222-2222-4222-8222-222222222222', SID3 = '33333333-3333-4333-8333-333333333333';
const LOCAL = { deviceId: DEV, deviceName: NAME, folder: 'D:\\资料\\高压釜项目' };
const READY = { api: 1, phase: 'ready', enabled: true, error: '', deviceId: DEV, deviceName: NAME, folder: LOCAL.folder, download: null };
const frames = (evs) => evs.map(([k, p]) => `event: ${k}\ndata: ${JSON.stringify(p)}\n\n`).join('');
const meta = ['meta', { sessionId: SID, intent: 'assistant', mode: 'assistant', local: LOCAL }];
const act = (more) => ({ askId: 'a1', kind: 'shell', deviceName: NAME, folder: LOCAL.folder, command: null, path: null, content: null, before: null, after: null, outside: null, truncated: false, waiting: 0, ...more });
const ask = (more) => ({ question: '助手要在这台电脑上做一件事，允许吗？', options: [{ label: '允许这一次', detail: null }, { label: '这次不允许', detail: null }], multiple: false, more: null, action: act(more) });
const asked = (more) => frames([meta, ['ask', ask(more)], ['done', { messageId: 'm-' + (more?.askId ?? 'a1') }]]);
const said = (text) => frames([meta, ['delta', { text }], ['done', { messageId: 'm-end' }]]);
const must = (ok, what) => { if (!ok) throw new Error(what); };

export default async function run() {
  const w = await open('local', { expected: /409/ });
  const { step, shot, go } = w;

  /** 一页：client 给 null 就是普通浏览器；给对象就是客户端，状态随时能改。 */
  let last = null;
  async function desk(client) {
    await last?.close();      // 同一个账号只能一处在线：上一页先关掉
    const s = { client, posts: [], sent: [], answers: [], chat: [], reply: [], polls: 0, on: null, turns: null };
    const { page: p, ctx } = await w.session(ADMIN);
    last = ctx;
    w.use(p);
    if (client) await p.route('**/__rtqen/**', async (r) => {
      const path = new URL(r.request().url()).pathname.slice('/__rtqen/'.length);
      if (path === 'ping') return r.fulfill({ body: 'rtqen' });
      if (path === 'status') return r.fulfill({ json: { version: '2026.12.31' } });
      if (!path.startsWith('goose/')) return r.fulfill({ status: 404, body: '' });
      if (s.client === 'old') return r.fulfill({ status: 404, body: '' });
      const cmd = path.slice(6);
      if (cmd === 'status') s.polls++;
      else { s.posts.push([cmd, r.request().postData()]); s.on?.(cmd); }
      return r.fulfill({ json: s.client });
    });
    const stream = (list) => (r) => {
      const next = list.shift() ?? { body: said('做完了。') };
      const x = typeof next === 'string' ? { body: next } : next;
      return x.status ? r.fulfill({ status: x.status, json: x.json }) : r.fulfill({ headers: { 'Content-Type': 'text/event-stream' }, body: x.body });
    };
    await p.route('**/api/chat/completions', (r) => { s.sent.push(r.request().postDataJSON()); return stream(s.chat)(r); });
    await p.route('**/api/chat/answer', (r) => { s.answers.push(r.request().postDataJSON()); return stream(s.reply)(r); });
    const at = '2026-12-31T20:05:00';
    await p.route('**/api/qa-sessions', (r) => r.fulfill({ json: [
      { id: SID, title: '整理釜盖资料', createdAt: at, updatedAt: at, projectId: null, local: LOCAL },
      { id: SID2, title: '另一台电脑上的', createdAt: at, updatedAt: at, projectId: null, local: { ...LOCAL, deviceId: 'dev-9', deviceName: 'LI-PC' } },
      { id: SID3, title: '服务器上的', createdAt: at, updatedAt: at, projectId: null, local: null }] }));
    await p.route('**/api/qa-sessions/*/timeline', (r) => r.fulfill({ json: { resume: null, turns: s.turns ?? [
      { kind: 'qa', id: 'u1', role: 'user', text: '把资料整理一下', sources: null, payload: null, genSessionId: null, templateName: null, at },
      { kind: 'qa', id: 'b1', role: 'assistant', text: '已经整理好了。', sources: null, payload: JSON.stringify({ kind: 'assistant', steps: [] }), genSessionId: null, templateName: null, at, messageId: 'mm1' }] } }));
    await p.route(/\/api\/(chat\/attachments|lit-tasks)\?sessionId=/, (r) => r.fulfill({ json: [] }));
    s.p = p;
    s.input = p.locator('textarea.composer-input').first();
    s.sendBtn = p.locator('.composer-send').first();
    s.bar = p.locator('.lc-bar');
    s.set = async (more, text) => { s.client = { ...READY, ...more }; if (text) await s.bar.getByText(text).first().waitFor({ timeout: 8000 }); };
    s.say = async (text) => { await s.input.fill(text); await s.sendBtn.click(); };
    s.menu = async () => { await p.locator('.pm-btn').first().click(); };
    s.blockedNow = async () => {
      const n = s.sent.length;
      await s.input.fill('试着发一句'); await s.input.press('Enter');
      must(await s.sendBtn.isDisabled(), '发送按钮还能点');
      await p.waitForTimeout(150);
      must(s.sent.length === n, '还是发出去了');
      must((await s.input.inputValue()).includes('试着发一句'), '打的字没了');
      await s.input.fill('');
    };
    s.openIt = async (title) => { await p.locator('.tk-row', { hasText: title }).first().click(); await p.getByText('已经整理好了').waitFor(); };
    await go('/chat'); await p.waitForTimeout(900);      // 等开屏动画过去，截图才干净
    return s;
  }

  await step('网页版：什么都不多出来，照旧发', async () => {
    const s = await desk(null);
    await s.menu();
    must(await s.p.getByText('在这台电脑上跑').count() === 0, '菜单里多了一项');
    await s.p.keyboard.press('Escape');
    must(await s.bar.count() === 0 && await s.p.locator('.lc-chip').count() === 0, '多了东西');
    s.chat.push(frames([['meta', { sessionId: SID3, intent: 'assistant' }], ['delta', { text: '做完了。' }], ['done', { messageId: 'x' }]]));
    await s.say('你好'); await s.p.getByText('做完了。').waitFor();
    must(!('local' in s.sent[0]), '带了 local');
    await shot('web-plain');
  });
  await step('网页版：打开在电脑上跑的对话，只能看', async () => {
    const s = await desk(null);
    await s.openIt('整理釜盖资料');
    await s.bar.getByText(`这条对话在「${NAME}」上，请在那台电脑的 RTQEN 里接着问`).waitFor();
    await s.blockedNow();
    const t = await s.p.locator('.ma-time').getAttribute('title');
    must(t === '2027-01-01 04:05', '时间不是北京时间：' + t);
    await shot('web-readonly');
  });
  await step('客户端太旧、这种电脑没有', async () => {
    let s = await desk('old');
    await s.menu(); await s.p.getByText('更新 RTQEN 以后，助手才能在这台电脑上干活').waitFor();
    must(await s.p.locator('.pm-local').isDisabled(), '太旧还能点');
    await shot('old-client');
    s = await desk({ ...READY, phase: 'unsupported', enabled: false });
    await s.menu(); must(await s.p.locator('.pm-local').count() === 0, '不支持还有开关');
  });
  await step('第一次打开：先说明，确认才开；下载、核对、连接、挑文件夹，没好之前都不能发', async () => {
    const s = await desk({ ...READY, phase: 'off', enabled: false, folder: '' });
    await s.menu(); await shot('menu-off');
    await s.p.locator('.pm-local').click();
    await s.p.getByText('不加密').waitFor(); await shot('intro');
    must(s.posts.length === 0, '没确认就开了');
    await s.p.getByRole('button', { name: '先不开' }).click(); must(s.posts.length === 0, '点了先不开还是开了');
    await s.menu(); await s.p.locator('.pm-local').click();
    s.on = (cmd) => { if (cmd === 'enable') s.client = { ...READY, phase: 'need_download', folder: '', download: { done: 0, total: 68 * MB } }; };
    await s.p.getByRole('button', { name: '打开', exact: true }).click();
    await s.bar.getByText('第一次用要下载约 68 MB').waitFor(); await s.blockedNow(); await shot('need-download');
    s.on = (cmd) => { if (cmd === 'download') s.client = { ...READY, phase: 'downloading', folder: '', download: { done: 25 * MB, total: 68 * MB } }; };
    await s.bar.getByRole('button', { name: '下载' }).click();
    await s.bar.getByText('正在下载 25 / 68 MB').waitFor(); await s.blockedNow();
    must(await s.bar.getByRole('progressbar').getAttribute('aria-valuenow') === '37', '进度不对'); await shot('downloading');
    const n = s.polls; await s.p.waitForTimeout(2300); must(s.polls - n >= 2, '下载时没有每秒问');
    s.on = (cmd) => { if (cmd === 'download/cancel') s.client = { ...READY, phase: 'need_download', folder: '', download: { done: 25 * MB, total: 68 * MB } }; };
    await s.bar.getByRole('button', { name: '取消' }).click(); await s.bar.getByText('第一次用要下载').waitFor();
    s.on = (cmd) => { if (cmd === 'download') s.client = { ...READY, phase: 'verifying', folder: '' }; };
    await s.bar.getByRole('button', { name: '下载' }).click();
    await s.bar.getByText('正在核对…').waitFor(); await s.blockedNow(); await shot('verifying');
    await s.set({ phase: 'starting', folder: '' }, '正在连接…'); await s.blockedNow(); await shot('linking');
    await s.set({ folder: '' }, '选一个工作文件夹'); await s.blockedNow(); await shot('no-folder');
    s.on = (cmd) => { if (cmd === 'folder') s.client = READY; };
    await s.bar.getByRole('button', { name: '选文件夹' }).click();
    await s.p.locator('.lc-chip').getByText('高压釜项目').waitFor();
    must(await s.bar.count() === 0, '好了还有提示'); await shot('ready');
    must((await s.p.locator('.lc-chip').getAttribute('title')).includes(LOCAL.folder), '悬停看不到完整路径');
    must(s.posts.every(([, body]) => !body), '给客户端带了参数');
    return s.posts.map(([c]) => c).join('、');
  });
  await step('起不来：原话和重试', async () => {
    const s = await desk({ ...READY, phase: 'failed', error: '下载的程序核对不上，没有使用' });
    await s.bar.getByText('下载的程序核对不上，没有使用').waitFor(); await s.blockedNow(); await shot('failed');
    s.on = () => { s.client = READY; };
    await s.bar.getByRole('button', { name: '重试' }).click(); await s.bar.waitFor({ state: 'detached' });
    must(s.posts[0][0] === 'enable', '重试发的不是 enable');
  });
  await step('点 × 去掉：这条在服务器上跑，不带电脑编号；菜单里关掉才是真关', async () => {
    const s = await desk(READY);
    await s.p.getByRole('button', { name: /不在这台电脑上跑/ }).click();
    s.chat.push(frames([['meta', { sessionId: SID3, intent: 'assistant', local: null }], ['delta', { text: '做完了。' }], ['done', { messageId: 'x' }]]));
    await s.say('在服务器上答'); await s.p.getByText('做完了。').waitFor();
    must(!s.sent[0].local && s.posts.length === 0, '去掉了还带着，或者把整个关了');
    await s.menu(); must(await s.p.locator('.pm-local').isDisabled(), '开过的对话还能换地方'); await shot('server-chat-menu');
    const t = await desk(READY);
    await t.p.locator('.lc-chip').waitFor(); await t.menu(); await shot('menu-on');
    t.on = () => { t.client = { ...READY, phase: 'off', enabled: false }; };
    await t.p.locator('.pm-local').click(); await t.p.locator('.lc-chip').waitFor({ state: 'detached' });
    must(t.posts[0][0] === 'disable', '没有关');
  });
  await step('跑命令的确认卡：完整命令、看不见的字符、标签只当文字；回车不算同意；允许发的是 allow_once', async () => {
    const s = await desk(READY);
    const command = 'Get-ChildItem -Recurse | Where-Object { $_.Name -like "*釜盖*" }\n'
      + Array.from({ length: 40 }, (_, i) => `Copy-Item "文件${i + 1}.docx" "整理好的\\"`).join('\n') + '\n<img src=x onerror="window.hit=1"> **粗** \u202Etxt.exe\nRemove-Item 最后一行';
    s.chat.push(asked({ command, waiting: 2 }));
    await s.say('把资料整理一下');
    const card = s.p.locator('.lc-ask:not(.done)');
    await card.getByText(`要在「${NAME}」上跑一条命令，允许吗？`).waitFor();
    must(s.sent[0].local?.deviceId === DEV, '新对话没带电脑编号');
    const pre = card.locator('pre');
    must(await pre.textContent() === command.replace('\u202E', '⟨U+202E⟩'), '命令不是原样');
    must(await pre.locator('*').count() === 0 && !(await s.p.evaluate(() => window.hit)), '标签被当成网页了');
    await card.getByText('共 43 行').waitFor(); await card.getByText('往下还有').waitFor(); await card.getByText('后面还有 2 件').waitFor();
    must((await card.getByRole('button').allInnerTexts()).join() === '这次不允许,允许这一次', '按钮不对');
    must(await card.locator('input').count() === 0, '有补充说明');
    const allow = card.getByRole('button', { name: '允许这一次' });
    await s.p.waitForTimeout(800); await shot('ask-shell'); await allow.focus(); await s.p.keyboard.press('Enter'); await s.p.waitForTimeout(150);
    must(s.answers.length === 0, '回车就同意了');
    await pre.evaluate((el) => { el.scrollTop = el.scrollHeight; }); await card.getByText('往下还有').waitFor({ state: 'detached' });
    await shot('ask-shell-end');
    s.reply.push(asked({ askId: 'a2', kind: 'write', path: 'D:\\别处\\说明.md', content: '# 说明\n\n**第一行**\n' + '很长的一行，不会往右藏起来。'.repeat(20), outside: true, truncated: true, waiting: 1 }));
    await allow.click();
    const two = s.p.locator('.lc-ask:not(.done)');
    await two.getByText('写一个文件').waitFor();
    must(JSON.stringify(s.answers[0]) === JSON.stringify({ sessionId: SID, askId: 'a1', optionId: 'allow_once' }), JSON.stringify(s.answers[0]));
    must(await two.getByRole('button', { name: '允许这一次' }).isDisabled(), '刚出来的卡马上能点');
    await two.getByText('不在工作文件夹里').waitFor(); await two.getByText('内容太长，只显示前面一部分').waitFor();
    must(await two.locator('strong, h1').count() === 0, '内容走了 Markdown');
    must(await two.locator('pre').last().evaluate((el) => el.scrollWidth <= el.clientWidth + 1), '长的一行往右藏了');
    await s.p.getByText('你允许了这一次').waitFor(); await s.p.waitForTimeout(800); await shot('ask-write');
    s.reply.push(asked({ askId: 'a3', kind: 'edit', path: LOCAL.folder + '\\报价.csv', before: '单价,1180\n数量,2', after: '单价,1280\n数量,2', outside: false }));
    await two.getByRole('button', { name: '这次不允许' }).click();
    const three = s.p.locator('.lc-ask:not(.done)').filter({ hasText: '改一个文件' });
    await three.getByText('改后').waitFor(); must(s.answers[1].optionId === 'reject_once', '不允许发错了'); await s.p.waitForTimeout(800); await shot('ask-edit');
    s.reply.push(said('都整理好了。'));
    await three.getByRole('button', { name: '允许这一次' }).click(); await s.p.getByText('都整理好了。').waitFor();
    await s.p.waitForTimeout(300); await shot('ask-done');
    must(s.sent.length === 1, '确认走了 completions');
    await s.p.locator('.lc-chip').getByText('高压釜项目').waitFor();
    must(await s.p.locator('.lc-chip button').count() === 0, '开过的对话还能换文件夹');
  });
  await step('卡片过期：说明作废，不再能点，不自动重发', async () => {
    const s = await desk(READY);
    s.chat.push(asked({ command: 'dir' })); await s.say('看看有什么');
    s.reply.push({ status: 409, json: { code: 'ASK_CHANGED', message: '这一步已经不在等你确认了' } });
    await s.p.locator('.lc-ask').getByRole('button', { name: '允许这一次' }).click();
    await s.p.getByText('这张卡已经作废：这一步已经不在等你确认了').waitFor();
    must(await s.p.locator('.lc-ask button').count() === 0 && s.answers.length === 1, '还能点或者重发了'); await shot('ask-void');
  });
  await step('重新打开等着确认的对话：卡还在，这台电脑上能答，别处只能看；答过的写明结果', async () => {
    const turn = (id, askId, answered) => ({ kind: 'qa', id, role: 'assistant', text: '', sources: null, genSessionId: null, templateName: null, at: '2026-12-31T20:05:00', messageId: id,
      payload: JSON.stringify({ kind: 'assistant', steps: [], ask: ask({ askId, command: 'dir ' + askId }), ...(answered ? { answered } : {}) }) });
    const turns = [turn('t1', 'b1', '允许这一次'), turn('t2', 'b2', '先别做了，换个问题'), turn('t3', 'b3')];
    let s = await desk(READY); s.turns = turns;
    await s.p.locator('.tk-row', { hasText: '整理釜盖资料' }).first().click();
    await s.p.getByText('你允许了这一次').waitFor(); await s.p.getByText('没有点允许，这一步没有做').waitFor();
    await s.p.locator('.lc-ask:not(.done)').getByRole('button', { name: '允许这一次' }).click(); await s.p.getByText('做完了。').waitFor();
    must(s.answers[0].askId === 'b3', '答的不是等着的那张');
    s = await desk(null); s.turns = turns;
    await s.p.locator('.tk-row', { hasText: '整理釜盖资料' }).first().click();
    const card = s.p.locator('.lc-ask:not(.done)'); await card.waitFor(); await s.p.waitForTimeout(800);
    must(await card.getByRole('button', { name: '允许这一次' }).isDisabled(), '网页上也能点允许'); await card.getByText('请在那台电脑的 RTQEN 里回答').waitFor(); await shot('ask-elsewhere');
  });
  await step('等确认时线断了：卡片不能点', async () => {
    const s = await desk(READY);
    s.chat.push(asked({ command: 'dir' })); await s.say('看看有什么');
    await s.p.locator('.lc-ask').waitFor();
    await s.set({ phase: 'linking' }, '正在等这台电脑连上');
    await s.p.getByText('这台电脑没连着，现在不能回答').waitFor();
    must(await s.p.locator('.lc-ask').getByRole('button', { name: '允许这一次' }).isDisabled(), '断了还能点'); await shot('ask-unlinked');
  });
  await step('答到一半线断：显示那句话和「接着做」，不自动重试；连上了才能接着做', async () => {
    const s = await desk(READY);
    s.chat.push(frames([meta, ['step', { id: 's1', tool: 'shell', label: '跑命令', detail: 'dir', result: null, status: 'running' }], ['delta', { text: '正在看文件夹' }],
      ['error', { code: 'LOCAL_LINK_LOST', message: '和你的电脑断开了，做到这里为止。连上以后可以接着做。' }]]));
    await s.input.fill('整理'); s.client = { ...READY, phase: 'linking' }; await s.sendBtn.click();
    await s.p.getByText('和你的电脑断开了，做到这里为止。连上以后可以接着做。').waitFor();
    await s.bar.getByText('正在等这台电脑连上').waitFor();
    const go2 = s.p.getByRole('button', { name: '接着做' });
    must(await go2.isDisabled(), '没连上就能接着做'); await s.blockedNow(); await s.p.waitForTimeout(2500);
    must(s.sent.length === 1, '自动重试了'); await shot('link-lost');
    s.client = READY; await s.bar.waitFor({ state: 'detached' });
    await shot('link-back'); await go2.click(); await s.p.getByText('做完了。').waitFor();
    must(s.sent[1].sessionId === SID && !s.sent[1].local, '接着做没在原来的对话里');
  });
  await step('别的电脑上的对话、关着的时候打开本机对话、服务器上的对话', async () => {
    const s = await desk(READY);
    await s.openIt('另一台电脑上的'); await s.bar.getByText('这条对话在「LI-PC」上').waitFor(); await s.blockedNow(); await shot('other-computer');
    await s.openIt('服务器上的'); await s.bar.waitFor({ state: 'detached' }); must(!(await s.p.locator('.lc-chip').count()), '服务器上的对话有标签');
    const t = await desk({ ...READY, phase: 'off', enabled: false });
    await t.openIt('整理釜盖资料'); await t.bar.getByText('正在等这台电脑连上').waitFor(); await t.blockedNow(); await shot('off-local-chat');
    t.on = () => { t.client = READY; };
    await t.bar.getByRole('button', { name: '打开' }).click(); await t.bar.waitFor({ state: 'detached' });
    must(t.posts[0][0] === 'enable', '没有打开');
  });
  await step('新对话被后端挡下：说原因，没有「接着做」，不改到服务器上', async () => {
    const s = await desk(READY);
    s.chat.push({ status: 409, json: { code: 'LOCAL_FOLDER_GONE', message: '工作文件夹不在了，重新选一个', folder: LOCAL.folder } });
    await s.say('整理'); await s.p.getByText('工作文件夹不在了，重新选一个').waitFor(); await s.p.waitForTimeout(1800);
    must(s.sent.length === 1 && !(await s.p.getByRole('button', { name: '接着做' }).count()), '重试了，或者有接着做'); await shot('refused');
  });
  return w.done();
}
