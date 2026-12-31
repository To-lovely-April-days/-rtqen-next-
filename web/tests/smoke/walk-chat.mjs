// 走查 · 对话：调工具、问用户、附件、各种卡片、做出来的文件、重新打开历史、点赞点踩、「＋」菜单、思考档位、停止。
import { ADMIN, PNG, docxFile, open, textFile, uniq, xlsxFile } from './lib.mjs';

/** 让假模型点名调一个工具（见 fake_model.py）。 */
const use = (name, args = {}) => `调工具 ${name} ${JSON.stringify(args)}`;
const block = (kind, title, data) => ['show_block', { kind, title, data }];
const CARDS = [
  block('metrics', '关键数字', { items: [{ label: '设计压力', value: '12', unit: 'MPa' }] }),
  block('callout', '先做气密', { tone: '注意', title: '先做气密', text: '升压前先做气密试验。' }),
  block('chart', '柱图', { type: 'bar', categories: ['一月', '二月'], series: [{ name: '台', values: [3, 5] }] }),
  block('steps', '步骤', { items: [{ title: '断电', detail: '挂牌' }, { title: '换轴承' }] }),
  block('timeline', '进度', { items: [{ date: '2026-11-02', title: '下单', status: 'done' }] }),
  block('checklist', '检查', { items: [{ text: '垫片' }] }),
  block('options', '方案', { items: [{ name: 'A', price: '10 万', pros: ['快'], cons: ['贵'], recommended: true }] }),
  block('formula', '壁厚', { formula: 'δ = P·D / (2·σ)', vars: [{ symbol: 'P', name: '压力', value: '16 MPa' }], result: { expr: '1.25*16*1.0', value: '20.0 MPa' } }),
  block('flow', '流程', { nodes: [{ id: 'a', label: '进料' }, { id: 'b', label: '反应' }], edges: [{ from: 'a', to: 'b' }] }),
  block('datasheet', '数据表', { header: [{ label: '位号', value: 'R-101' }], sections: [{ title: '工况', col_a: '釜内', col_b: '夹套', rows: [{ name: '压力', a: '10', b: '0.6', unit: 'MPa' }] }] }),
  block('deviation', '偏离', { items: [{ clause: '3.1', requirement: '316L', response: '316L', type: '无偏离' }] }),
  block('window', '操作窗口', { items: [{ name: '温度', unit: '℃', max: 250, normal: [80, 160], alarm: [60, 200], design: 220, ask: 180, verdict: '可以' }], conclusion: '在窗口内' }),
  block('fault_tree', '故障', { symptom: '搅拌停机', causes: [{ cause: '轴承磨损', likelihood: '高', check: '听声音', fix: '换轴承' }] }),
  block('risk_matrix', '风险', { items: [{ id: 'R1', title: '超压', likelihood: 2, severity: 5, measure: '爆破片' }] }),
  block('bom', '清单', { items: [{ level: 0, name: '高压釜', qty: 1 }, { level: 1, name: '釜盖', qty: 1, material: '316L' }] }),
  block('properties', '物性', { substance: '甲醇', cas: '67-56-1', condition: '25 ℃', items: [{ name: '密度', value: '0.791', unit: 'g/mL' }] }),
  block('match', '选型', { model: 'CJF-5L', basis: '需求', items: [{ need: '压力', required: '10 MPa', offered: '12 MPa', ok: 'yes' }] }),
  block('followups', '后续', { items: [{ task: '发报价', owner: '张', due: '2026-12-01', status: '待办' }] }),
  block('gantt', '工期', { tasks: [{ name: '制造', start: '2026-11-02', end: '2026-11-20', status: 'doing' }], today: '2026-11-10' }),
  block('pfd', '工艺流程图', { units: [{ id: 'R-101', type: 'reactor', label: '反应釜' }, { id: 'E-101', type: 'cooler', label: '冷却器' }], streams: [{ id: '1', from: '', to: 'R-101', label: '进料', flow: 100, unit: 'kg/h' }, { id: '2', from: 'R-101', to: 'E-101' }] }),
  block('pid', '管道仪表图', { equipment: [{ tag: 'R-101', type: 'reactor', label: '反应釜' }], lines: [{ id: 'P-1001-50-A1', from: '', to: 'R-101', label: '原料来', size: 'DN50', valves: [{ type: 'ball' }] }], instruments: [{ tag: 'TIC-101', on: 'R-101', location: 'dcs' }] }),
  block('molecule', '分子', { smiles: 'CO', name: '甲醇', cas: '67-56-1' }),
  block('reaction', '反应', { reactants: [{ coef: 1, formula: 'CO', name: '一氧化碳' }, { coef: 2, formula: 'H2', name: '氢气' }], products: [{ coef: 1, formula: 'CH3OH', name: '甲醇' }], above: '催化剂' }),
  block('equipment', '设备简图', { type: 'vertical_vessel', diameter: 600, length: 1200, head: '椭圆封头', nozzles: [{ id: 'N1', size: 'DN50', service: '进料', position: 'top' }] }),
  block('interlock', '联锁', { causes: [{ id: 'C1', tag: 'LT-101', condition: '液位 ≥ 85%' }], effects: [{ id: 'E1', tag: 'XV-101', action: '关进料阀' }], links: [{ cause: 'C1', effect: 'E1' }] }),
  block('thermal', '热安全', { reaction: '加氢', dH: -120, conc: 2, density: 0.9, cp: 2.1, Tp: 80, MTT: 160 }),
  ['show_table', { kind: 'plain', title: '参数表', columns: [{ label: '项' }, { label: '值', type: 'number' }], rows: [['容积', '5']] }],
  ['inquiry_form', { title: '缺项单', groups: [{ name: '工艺', items: [{ field: '压力', status: 'known', value: '10 MPa' }, { field: '介质', status: 'must', why: '选材质' }] }] }],
  ['hazard_lookup', { chemicals: ['甲醇'], processes: ['加氢'], query: '甲醇' }],
  ['calculate', { expression: '1.25*16' }],
];

export default async function run() {
  const w = await open('chat');
  const { step, shot, go, call, clickFor, settle, noError } = w;
  const admin = await w.session(ADMIN);
  const tag = uniq();
  // 售前账号：聊天、翻译、资料夹都有（管理员默认没有「翻译」，整份翻译的工具就不给）
  const p = (await w.session(await w.newUser(admin.token, 'presales', '走查对话'))).page;
  w.use(p);
  const input = p.locator('textarea.composer-input').first();
  /** 发一句，等这一轮说完。 */
  const ask = async (text, done = /结果在上面|我是假模型/) => {
    const before = await p.locator('.chat-assistant').count();
    await input.fill(text);
    await p.locator('.composer-send').first().click();
    const last = p.locator('.chat-assistant').nth(before);
    await last.waitFor({ timeout: 15000 });
    if (done) await last.getByText(done).first().waitFor({ timeout: 60000 });
    await p.locator('.composer-stop').waitFor({ state: 'detached', timeout: 60000 });
    await settle(p, 1500);
    return last;
  };
  const fresh = async () => { await go('/chat'); await input.waitFor(); };

  await step('查资料：步骤、参考资料、引用', async () => {
    const kb = (await call('GET', '/api/kbs', { token: admin.token })).find((k) => k.tier === 'Private');
    await call('POST', '/api/documents', { token: admin.token, multipart: { file: textFile(`对话用的密封说明-${tag}.txt`, '高压反应釜的密封：常用金属缠绕垫片，升压前先做气密试验。'), kbIds: kb.id, classification: 'Internal' } });
    for (let i = 0; i < 30; i++) {
      const d = (await call('GET', '/api/documents', { token: admin.token })).find((x) => (x.title ?? '').includes(tag));
      if (d?.parseStatus === 'Parsed') break;
      if (d?.parseStatus === 'NotParsed') await call('POST', '/api/documents/parse', { token: admin.token, json: { docIds: [d.id] } });
      await p.waitForTimeout(500);
    }
    await fresh();
    const a = await ask(use('search_knowledge', { query: '高压釜 密封 垫片' }));
    await shot('kb');
    const refs = p.getByRole('complementary', { name: '参考资料' });
    await refs.waitFor();
    await refs.getByRole('button', { name: /打开原文/ }).first().click();
    await settle(); await shot('kb-open');
    await a.locator('.as-steps-hd').first().click().catch(() => {});
  });
  await step('刷新后从左边打开历史，步骤和参考资料还在', async () => {
    await go('/chat');
    await p.locator('.tk-row').first().click();
    await p.getByText('结果在上面').first().waitFor();
    await p.locator('.as-steps-hd').first().waitFor();
    await p.getByRole('button', { name: /参考资料/ }).first().waitFor();
    await settle(); await shot('history');
  });
  await step('点「有帮助」「没帮上」、朗读导出菜单', async () => {
    await clickFor(p.getByRole('button', { name: '有帮助' }).last(), 'POST', '/feedback');
    await p.getByRole('button', { name: /^没帮上/ }).last().click();
    await p.locator('.fb-chip').first().click();
    await p.locator('.fb-panel textarea').fill('走查写的');
    await clickFor(p.locator('.fb-send'), 'POST', '/feedback');
    await p.getByRole('button', { name: /^导出成/ }).last().click();
    await shot('export-menu');
    const [dl] = await Promise.all([p.waitForEvent('download'), clickFor(p.getByRole('menuitem', { name: '导出 Word' }), 'POST', '/api/export/docx')]);
    return dl.suggestedFilename();
  });
  await step('回答的排版：表格、公式、代码、流程图、网页预览；导出 PPT、Excel', async () => {
    await fresh();
    const md = '# 标题一\n\n| 项 | 值 |\n|---|---|\n| 容积 | 5 L |\n\n行内 $P=\\rho g h$\n\n```python\nprint(1)\n```\n\n```mermaid\ngraph LR; A-->B\n```\n\n```html\n<h1>走查网页</h1><p>一段够长的说明文字。</p>\n```\n\n排完了。';
    await ask(`照着说 <<<${md}>>>`, /排完了/);
    await p.locator('.katex').first().waitFor();
    await p.locator('.rv-mermaid svg').first().waitFor({ timeout: 15000 }).catch(() => { throw new Error('流程图没画出来'); });
    await p.getByRole('complementary', { name: '预览' }).waitFor();
    await p.frameLocator('iframe').first().getByText('走查网页').waitFor();
    await shot('prose');
    await p.getByRole('button', { name: '关闭预览' }).click();
    const run = p.locator('.cb-btn.run').first();
    await run.waitFor();
    await run.click(); await p.locator('.cb-run').waitFor({ timeout: 20000 }); await shot('python-run');
    for (const k of ['导出 PPT', /^导出 Excel/]) {
      await p.getByRole('button', { name: /^导出成/ }).last().click();
      await Promise.all([p.waitForEvent('download', { timeout: 20000 }), p.getByRole('menuitem', { name: k }).click()]);
    }
  });
  await step('读网页：右边打开阅读模式', async () => {
    await fresh();
    await ask(use('open_webpage', { url: 'https://example.com/' }));
    await p.getByRole('complementary', { name: '预览' }).waitFor();
    await settle(p, 5000); await shot('webpage');
  });
  await step('请用户确认的卡：选一个，接着做；重新打开还在', async () => {
    await fresh();
    const a = await ask(use('ask_user', { question: '用哪台釜？', options: [{ label: '5L 高压釜', detail: '316L' }, { label: '10L 高压釜', detail: 'C276' }] }), /用哪台釜/);
    await shot('ask');
    await a.getByRole('radio', { name: /5L 高压釜/ }).click();
    const before = await p.locator('.chat-assistant').count();
    await a.getByRole('button', { name: '确认并继续' }).click();
    await p.locator('.chat-assistant').nth(before).getByText(/我是假模型|结果在上面/).first().waitFor({ timeout: 60000 });
    await p.locator('.composer-stop').waitFor({ state: 'detached', timeout: 60000 });
    await settle();
    await go('/chat');
    await p.locator('.tk-row').first().click();
    await p.getByText('你的回答：5L 高压釜').waitFor();
    await shot('ask-answered');
  });
  await step('附件：传图片和表格、问、预览、重新打开还在', async () => {
    await fresh();
    await p.locator('input[type=file][accept]').first().setInputFiles([xlsxFile('需求表.xlsx', [['项', '值'], ['容积', '5 L']]), { name: '铭牌.png', mimeType: 'image/png', buffer: PNG }]);
    await p.locator('.att').nth(1).waitFor();
    await p.waitForFunction(() => document.querySelectorAll('.att-uploading, .att-parsing').length === 0, null, { timeout: 20000 });
    await shot('attachments');
    await ask(use('read_attachments', { query: '容积' }));
    const chip = p.locator('button.sess-file', { hasText: '需求表.xlsx' });
    await chip.click();
    await p.getByRole('complementary', { name: '预览' }).getByText('容积').first().waitFor();
    await shot('attachment-preview');
    await go('/chat');
    await p.locator('.tk-row').first().click();
    await chip.waitFor();
  });
  await step('回答里的卡片：每一种都画得出来，重新打开也一样', async () => {
    await fresh();
    const bad = [];
    for (let i = 0; i < CARDS.length; i += 6) {
      const part = CARDS.slice(i, i + 6);
      const a = await ask(part.map(([n, x]) => use(n, x)).join('\n'));
      for (const [n, x] of part) if (n.startsWith('show_') && await a.getByText(x.title).count() === 0) bad.push(x.kind ?? n);
      await shot('cards-' + (i / 6 + 1));
    }
    const n = await p.locator('.chat-assistant .rc, .chat-assistant section').count();
    await go('/chat');
    await p.locator('.tk-row').first().click();
    await p.getByText('参数表').first().waitFor();
    await p.waitForTimeout(1500);
    const again = await p.locator('.chat-assistant .rc, .chat-assistant section').count();
    await shot('cards-history');
    if (bad.length) throw new Error('没画出来：' + bad.join('、'));
    if (again !== n) throw new Error(`当时 ${n} 张，重新打开 ${again} 张`);
    return `${CARDS.length} 种，${n} 张`;
  });
  await step('做出来的文件：整份翻译出文件卡、预览、下载', async () => {
    await fresh();
    await p.locator('input[type=file][accept]').first().setInputFiles([await docxFile('说明.docx', ['高压釜一台。', '升压前做气密试验。'])]);
    await p.locator('.att').first().waitFor();
    await p.waitForFunction(() => document.querySelectorAll('.att-uploading, .att-parsing').length === 0, null, { timeout: 20000 });
    const a = await ask(use('translate_file', { file: '说明.docx', direction: 'zh2en' }));
    await shot('file-card');
    await a.locator('.rc-file').waitFor();
    const [dl] = await Promise.all([p.waitForEvent('download', { timeout: 15000 }), a.locator('.rc-file').getByRole('button', { name: /下载/ }).first().click()]);
    await go('/chat');
    await p.locator('.tk-row').first().click();
    const again = p.locator('.rc-file').first();
    await again.waitFor();
    await Promise.all([p.waitForEvent('download', { timeout: 15000 }), again.getByRole('button', { name: /下载/ }).first().click()]);
    return dl.suggestedFilename();
  });
  await step('做 PPT：没有沙箱时说清楚做不了', async () => {
    await call('PUT', '/api/config', { token: admin.token, json: { values: { 'assistant.file.pptx': 'on' } } });
    await fresh();
    const a = await ask(use('make_ppt', { title: '走查汇报', pages: [{ type: 'cover', title: '走查汇报' }, { type: 'list', title: '要点', bullets: ['气密试验', '缠绕垫片'] }, { type: 'end', title: '谢谢' }] }));
    await a.locator('.as-steps-hd').first().click();
    await settle(); await shot('ppt');
    return (await a.locator('.as-steps').first().innerText()).replace(/\s+/g, ' ').slice(0, 160);
  });
  await step('记住一件事（记忆小条）', async () => {
    await fresh();
    await ask(use('remember', { text: '报价按含税价写', kind: '偏好' }));
    await p.locator('.mem-pill').waitFor();
    await shot('memory');
  });
  await step('「＋」菜单：插件、技能、资料范围、项目；思考档位', async () => {
    await fresh();
    const plus = p.locator('.pm-btn').first();
    await plus.click(); await shot('plus');
    const items = await p.locator('.pm-pop .pm-i').allInnerTexts();
    for (const name of ['插件', '资料范围', '项目']) {
      const it = p.locator('.pm-pop .pm-i', { hasText: name }).first();
      if (await it.count() === 0) throw new Error('「＋」里没有' + name + '：' + items.join('、'));
      await it.click(); await shot('plus-' + name); await p.locator('.pm-back').click();
    }
    await p.keyboard.press('Escape');
    await p.locator('.think-btn').first().click();
    const opts = await p.locator('.think-opt').allInnerTexts();
    await shot('think');
    await p.locator('.think-opt').nth(1).click();
    await ask('你好');
    return opts.map((x) => x.split('\n')[0]).join('、');
  });
  await step('停止生成', async () => {
    await fresh();
    await input.fill(use('run_python', { code: 'print(1)' }));
    await p.locator('.composer-send').first().click();
    await p.locator('.composer-stop').click({ timeout: 10000 }).catch(() => {});
    await p.locator('.composer-stop').waitFor({ state: 'detached', timeout: 20000 });
    await settle(); await shot('stopped');
    await ask('你好');
  });
  await step('文献任务：建议卡', async () => {
    await fresh();
    await ask(use('propose_lit_task', { topic: '苯酚加氢', keywords: ['phenol hydrogenation'], fields: ['温度', '压力'], purpose: '选型参考', target: 5 }));
    await noError(); await shot('lit');
  });
  await step('找任务、批量删除', async () => {
    await fresh();
    await p.getByRole('button', { name: '找任务' }).click();
    await p.locator('.side-search').fill('调工具');
    await shot('search');
    await p.getByRole('button', { name: /批量删除/ }).click();
    await p.locator('.tk-row').first().click();
    await p.locator('.tk-del', { hasText: /删/ }).first().click();
    const sure = p.locator('.tk-del.danger');
    await sure.waitFor();
    await clickFor(sure, 'POST', '/api/qa-sessions/hide');
  });
  return w.done();
}
