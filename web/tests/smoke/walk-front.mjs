// 走查 · 前台其余几页：技能库、智能体、学术发现、商机线索、项目库、翻译、老的问答页、电脑助手、首页的几个弹窗。
// 学术发现、首页推荐要连外网的论文库（OpenAlex）；连不上时页面会写明，这里只看页面有没有坏。
import { ADMIN, docxFile, open, uniq, xlsxFile } from './lib.mjs';

export default async function run() {
  const w = await open('front');
  const { step, shot, go, call, clickFor, settle, noError } = w;
  const admin = await w.session(ADMIN);
  const tag = uniq();
  const s = await w.session(await w.newUser(admin.token, 'presales', '走查售前'));
  const p = s.page;
  w.use(p);

  await step('首页：选推荐方向、常用开头', async () => {
    await go('/chat');
    await p.locator('.hm3-chip').first().click();
    if (!(await p.locator('textarea.composer-input').inputValue())) throw new Error('点了开头，输入框还是空的');
    await p.getByRole('button', { name: '换方向' }).click();
    const d = p.getByRole('dialog', { name: '你最近在做什么？' });
    await d.getByText('腐蚀', { exact: true }).first().click();
    await shot('interests');
    await clickFor(d.getByRole('button', { name: /保存1个方向/ }), 'PUT', '/api/discover/interests');
    await d.waitFor({ state: 'detached' });
    await settle(p, 8000); await shot('home');
  });
  await step('技能库：分类、搜索、看说明、卸载、再装、使用', async () => {
    await go('/skill-store');
    await p.locator('.ss-card h3').first().waitFor();
    for (const t of await p.locator('.ss-tab').all()) await t.click();
    await p.locator('.ss-tab.all').click();
    await shot('skill-store');
    const name = await p.locator('.ss-card h3').first().innerText();
    await p.getByLabel('搜索技能').fill(name);
    await p.locator('.ss-card').first().click();
    const d = p.getByRole('dialog');
    await d.getByText('技能描述').waitFor();
    await shot('skill-dialog');
    await d.getByRole('button', { name: '卸载' }).click();
    await clickFor(p.getByRole('alertdialog').getByRole('button', { name: '确认卸载' }), 'DELETE', '/api/skill-store/');
    await clickFor(d.getByRole('button', { name: '安装' }), 'PUT', '/api/skill-store/');
    await d.getByText('已安装').waitFor();
    await d.getByRole('button', { name: '关闭' }).last().click();
    await p.locator('.ss-card').first().hover();
    await p.locator('.ss-card').first().getByRole('button', { name: '使用' }).click();
    await p.waitForURL(/\/chat$/);
    await p.locator('.chipx', { hasText: name }).waitFor();
  });
  await step('智能体：每一个都进欢迎页', async () => {
    await go('/agents');
    const cards = p.locator('.agl-card');
    const n = await cards.count();
    await shot('agents');
    const names = [];
    for (let i = 0; i < n; i++) {
      if (new URL(p.url()).pathname !== '/agents') await go('/agents');
      const name = await cards.nth(i).locator('h3').innerText();
      await cards.nth(i).click();
      if (name === '电脑助手') { await p.waitForURL(/\/pc$/); await settle(); await shot('pc'); continue; }
      await p.locator('.agw-n', { hasText: name }).waitFor();
      names.push(name);
      if (i === 1) { await p.locator('.agw-ask').first().click(); await shot('agent-welcome'); }
    }
    return names.length + ' 个';
  });
  await step('学术发现：订关键词、期刊库、搜、收藏、点赞、速览', async () => {
    await go('/discover');
    await p.getByRole('button', { name: '订阅关键词' }).click();
    await p.getByRole('textbox', { name: '关键词' }).fill('hydrogenation reactor');
    await Promise.all([p.waitForResponse((r) => r.url().includes('/api/academic/subs') && r.request().method() === 'POST'), p.keyboard.press('Enter')]);
    await p.locator('.aca-it', { hasText: 'hydrogenation reactor' }).waitFor();
    await p.locator('.aca-card:not(.aca-skel), .aca-err, .aca-empty').first().waitFor({ timeout: 25000 });
    await settle(p, 5000);
    await shot('academic');
    const card = p.locator('.aca-card:not(.aca-skel)').first();
    if (await card.count()) {
      await clickFor(card.getByRole('button', { name: '收藏' }), 'PUT', '/fav');
      await clickFor(card.getByRole('button', { name: /点赞/ }), 'PUT', '/like');
      await p.getByRole('button', { name: '我的收藏' }).click();
      await p.locator('.aca-card:not(.aca-skel)').first().waitFor();
      await shot('academic-favs');
    }
    await p.getByRole('button', { name: '所有订阅' }).click();
    await p.getByRole('button', { name: '点击生成' }).click();
    await p.waitForTimeout(300);
    await p.getByRole('button', { name: /重新生成|点击生成/ }).waitFor({ timeout: 40000 });
    await shot('academic-brief');
    await p.getByRole('button', { name: '期刊库', exact: true }).click();
    await p.locator('.aca-j, .aca-err, .aca-empty, .aca-card:not(.aca-skel)').first().waitFor({ timeout: 25000 });
    await shot('academic-lib');
    await p.getByRole('button', { name: '中国期刊' }).click();
    await p.locator('.aca-j, .aca-err, .aca-empty, .aca-card:not(.aca-skel)').first().waitFor({ timeout: 25000 });
    await settle(p, 4000); await shot('academic-cn');
    for (const x of await call('GET', '/api/academic/subs', { token: s.token })) await call('DELETE', '/api/academic/subs/' + x.id, { token: s.token });
  });
  await step('商机线索：筛选、关键词（管理员）', async () => {
    await go('/leads'); await noError();
    const a = admin.page;
    w.use(a);
    await go('/leads'); await noError();
    for (const t of await a.locator('.ldp-utabs .t').all()) await t.click();
    await a.getByRole('button', { name: /关键词 \d+ 个/ }).click();
    await a.getByRole('button', { name: /改关键词/ }).click();
    await a.locator('.ldp-words-in').fill('反应釜、高压釜');
    await clickFor(a.getByRole('button', { name: '保存', exact: true }), 'PUT', '/api/leads/keywords');
    await a.getByText('关键词改好了').waitFor();
    await shot('leads');
  });
  w.use(p);
  const proj = '走查项目' + tag;
  await step('项目库：新建、上传、改名、下载、在项目里提问、删掉', async () => {
    await go('/project-lib');
    await p.getByRole('button', { name: '新建项目' }).first().click();
    const d = p.getByRole('dialog');
    await d.getByPlaceholder('输入项目名称...').fill(proj);
    await d.locator('.npd-more').click();
    await d.locator('textarea').fill('客户最在意交期');
    await shot('project-new');
    await clickFor(d.getByRole('button', { name: '创建' }), 'POST', /\/api\/chat-projects$/);
    await d.waitFor({ state: 'detached' });
    await p.locator('.pjl-it', { hasText: proj }).click();
    const [up] = await Promise.all([p.waitForResponse((r) => /chat-projects\/[^/]+\/files$/.test(r.url()) && r.request().method() === 'POST'),
      p.locator('input[type=file][multiple]').first().setInputFiles([xlsxFile('项目需求.xlsx', [['项', '值'], ['容积', '5 L']])])]);
    if (!up.ok()) throw new Error('上传 ' + up.status() + await up.text());
    await p.getByText('项目需求.xlsx').first().waitFor();
    await p.getByRole('button', { name: '修改名称' }).click();
    await p.locator('.pjl-rn').fill('项目需求二.xlsx');
    await Promise.all([p.waitForResponse((r) => r.url().includes('/files/') && ['PUT', 'PATCH'].includes(r.request().method())), p.keyboard.press('Enter')]);
    await p.getByText('项目需求二.xlsx').first().waitFor();
    await shot('project-lib');
    const [dl] = await Promise.all([p.waitForEvent('download'), p.getByRole('button', { name: '下载文件' }).click()]);
    if (dl.suggestedFilename() !== '项目需求二.xlsx') throw new Error('下载下来叫 ' + dl.suggestedFilename());
    await p.getByRole('button', { name: '在这个项目里提问' }).click();
    await p.waitForURL(/\/chat/);
    await p.getByText('这个项目的对话').or(p.locator('.pjh-convs')).first().waitFor();
    await p.getByText('客户最在意交期').waitFor();
    await settle(); await shot('project-home');
    await go('/project-lib');
    await p.locator('.pjl-it', { hasText: proj }).click();
    await clickFor(p.getByRole('button', { name: '删除项目' }), 'DELETE', '/api/chat-projects/');
  });
  await step('翻译：文本', async () => {
    await go('/translate');
    await p.getByPlaceholder(/^粘贴要翻译/).fill('金属缠绕垫片用于高压釜密封。');
    await clickFor(p.locator('form button[type=submit]'), 'POST', '/api/translate');
    await p.getByText('Translated: 金属缠绕垫片').first().waitFor();
    await settle(); await shot('translate');
  });
  await step('翻译：整份 Word、提交术语修正', async () => {
    const zh = '走查缠绕垫' + tag;
    await call('POST', '/api/terms', { token: admin.token, json: { domain: '密封', zh, en: 'wound gasket', note: null } });
    await go('/translate');
    await p.getByPlaceholder(/^粘贴要翻译/).fill(`${zh}用于釜盖。`);
    await clickFor(p.locator('form button[type=submit]'), 'POST', '/api/translate');
    await p.getByRole('button', { name: /译法不当/ }).first().click();
    await p.locator('form input').filter({ visible: true }).first().fill('spiral wound gasket');
    await clickFor(p.getByRole('button', { name: '提交', exact: true }), 'POST', '/api/terms');
    await p.getByRole('button', { name: '知道了' }).click();
    await p.getByText(/^文档翻译/).first().click();
    const [r] = await Promise.all([p.waitForResponse((x) => x.url().endsWith('/api/translate/file'), { timeout: 30000 }),
      p.locator('input[type=file][accept=".docx"]').setInputFiles(await docxFile('走查合同.docx', ['高压釜一台。', '甲方：某某大学。', '乙方：霍桐。']))]);
    if (!r.ok()) throw new Error(r.status() + await r.text());
    await p.getByText('回填报告').waitFor();
    await shot('translate-file');
    const [dl] = await Promise.all([p.waitForEvent('download'), p.getByRole('button', { name: /下载/ }).first().click()]);
    return dl.suggestedFilename();
  });
  await step('老的问答页', async () => {
    await go('/qa');
    await p.getByPlaceholder(/^提问，回车发送/).fill('你好');
    await p.keyboard.press('Enter');
    await p.getByText('我是假模型').first().waitFor({ timeout: 40000 });
    await settle(); await noError(); await shot('qa');
  });
  await step('收起、展开左栏', async () => {
    await go('/chat');
    await p.getByRole('button', { name: '收起左栏' }).click();
    await shot('side-min');
    await p.getByRole('button', { name: '展开左栏' }).click();
  });
  return w.done();
}
