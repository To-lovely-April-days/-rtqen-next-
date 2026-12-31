// 走查 · 管理后台：首页、资料管理、知识库、价格库、元数据、回答质量、技能、国家目录、用户、设置、审计统计。
import { ADMIN, open, textFile, uniq, xlsxFile } from './lib.mjs';

const priceRows = (k) => [
  ['物料代码', '名称', '规格', '材质', '单位', '含税单价', '供应商', '货期'],
  ['GC-001', 'C276 无缝管', 'φ25×2', 'C276', '米', 1180 * k, '宝钛', '30 天'],
  ['GC-002', '316L 无缝管', 'φ25×2', '316L', '米', 96 * k, '久立', '7 天'],
  ['GC-003', '316L 封头', 'DN600', '316L', '件', 820, '久立', '15 天'],
];

export default async function run() {
  const w = await open('admin');
  const { step, shot, go, call, clickFor, settle, noError } = w;
  const { page, token } = await w.session(ADMIN);
  w.use(page);
  const tag = uniq();

  await step('后台首页', async () => { await go('/admin'); await noError(); await shot('home'); });

  await step('资料管理：清单、筛选、解析进度、审核、上传统计', async () => {
    const kbs = await call('GET', '/api/kbs', { token });
    const kb = kbs.find((k) => k.tier === 'Private');
    await call('POST', '/api/documents', { token, multipart: { file: textFile(`走查密封说明-${tag}.txt`, '高压反应釜的密封：常用金属缠绕垫片。\n\n升压前先做气密试验。'), kbIds: kb.id, classification: 'Internal' } });
    await go('/admin/corpus');
    await page.getByText(`走查密封说明-${tag}`).first().waitFor();
    await shot('corpus');
    for (const t of ['queue', 'review', 'stats']) { await go('/admin/corpus?tab=' + t); await noError(); await shot('corpus-' + t); }
  });

  await step('资料管理：预览原文和分块', async () => {
    const docs = await call('GET', '/api/documents', { token });
    const d = docs.find((x) => x.title?.includes(tag) || x.fileName?.includes(tag));
    for (let i = 0; i < 20; i++) {
      const now = (await call('GET', '/api/documents', { token })).find((x) => x.id === d.id);
      if (now.parseStatus === 'Parsed') break;
      if (i === 0 && now.parseStatus === 'NotParsed') await call('POST', '/api/documents/parse', { token, json: { docIds: [d.id] } });
      await page.waitForTimeout(500);
    }
    await go(`/admin/corpus/${d.id}/preview`);
    await page.getByText('气密试验').first().waitFor();
    await shot('doc-preview');
  });

  await step('资料管理：自己传的移到最近删除，在资料夹里找回', async () => {
    const name = `走查删库文件-${tag}.txt`;
    const kb = (await call('GET', '/api/kbs', { token })).find((k) => k.tier === 'Private');
    await call('POST', '/api/documents', { token, multipart: { file: textFile(name, '删了还能找回。'), kbIds: kb.id, classification: 'Internal' } });
    await go('/admin/corpus');
    await page.getByText(name.replace('.txt', '')).first().click();
    await shot('corpus-detail');
    await clickFor(page.locator('.cp-side').getByRole('button', { name: '移到最近删除' }), 'DELETE', '/api/drive/files/');
    await page.locator('.cp-table').getByText(name.replace('.txt', '')).waitFor({ state: 'detached' });
    await go('/files');
    await page.locator('.dv-tr-b', { hasText: '最近删除' }).click();
    const row = page.locator('.dv-row.trash', { hasText: name });
    await row.getByText('直接传进资料库的').waitFor(); await shot('corpus-trash');
    await clickFor(row.getByRole('button', { name: '找回' }), 'POST', '/restore');
    await row.waitFor({ state: 'detached' });
    await go('/admin/corpus');
    await page.getByText(name.replace('.txt', '')).first().waitFor();
  });

  await step('资料管理：把一份设成只给某个部门，再改回全公司', async () => {
    const dept = '走查分公司' + tag, name = `走查限部门-${tag}`;
    await call('POST', '/api/departments', { token, json: { name: dept } });
    const kb = (await call('GET', '/api/kbs', { token })).find((k) => k.tier === 'Private');
    await call('POST', '/api/documents', { token, multipart: { file: textFile(name + '.txt', '只给分公司看。'), kbIds: kb.id, classification: 'Internal' } });
    await go('/admin/corpus');
    await page.getByText(name).first().click();
    const row = page.locator('.cp-scope');
    await row.getByText('全公司').waitFor();                      // 默认全公司
    await row.getByRole('button', { name: '改' }).click();
    const dlg = page.getByRole('dialog', { name: '谁能查到' });
    await dlg.waitFor();
    if (await dlg.locator('.dv-radio').count() !== 2) throw new Error('资料库里的只该有「全公司」「指定部门」两种');
    await dlg.getByText('指定部门').click();
    const pick = page.getByRole('dialog', { name: '分享给哪些部门' });
    await pick.locator('.dv-dp-r', { hasText: dept }).click(); await shot('corpus-scope-depts');
    await pick.getByRole('button', { name: '确定' }).click(); await shot('corpus-scope');
    await clickFor(dlg.getByRole('button', { name: '确定' }), 'PUT', '/share');
    await row.getByText(dept).waitFor(); await shot('corpus-scope-done');
    await row.getByRole('button', { name: '改' }).click();
    await dlg.getByText('全公司').click();
    await clickFor(dlg.getByRole('button', { name: '确定' }), 'PUT', '/share');
    await row.getByText('全公司').waitFor();
  });

  await step('知识库：新建', async () => {
    await go('/admin/kbs');
    await page.getByRole('button', { name: '新建知识库' }).click();
    await page.getByPlaceholder('库名称').fill('走查库' + tag);
    await page.getByPlaceholder('用途说明（可选）').fill('走查用');
    await clickFor(page.getByRole('button', { name: '创建' }), 'POST', '/api/kbs');
    await page.getByText('走查库' + tag).waitFor();
    await shot('kbs');
  });
  await step('知识库：共享库同步、公开库发布和撤回', async () => {
    // 全集团共用一套（STACK_HQ=true，自己就是总部）时没有「共享库同步」
    const hq = (await call('GET', '/api/auth/me', { token })).isHeadquarters;
    await page.getByText('公开库发布', { exact: true }).waitFor();
    const sync = page.getByText('共享库同步', { exact: true });
    if ((await sync.count() > 0) === !!hq) throw new Error(hq ? '自己就是总部，不该有「共享库同步」' : '没有「共享库同步」');
    if (!hq) {
      await sync.click();
      await page.getByRole('button', { name: '增量同步' }).click();
      await settle();
      await shot('kbs-sync');
    }
    await page.getByText('公开库发布', { exact: true }).click();
    await page.getByRole('button', { name: '发布文档到公开库' }).click();
    await clickFor(page.getByRole('button', { name: '建发布草稿' }).first(), 'POST', '/api/publish');
    const confirm = page.getByRole('button', { name: /确认发布/ }).first();
    await confirm.waitFor();
    // 副本要先解析好才能确认；页面自己不刷新，隔一会儿重新打开看
    for (let i = 0; i < 10 && await confirm.isDisabled(); i++) {
      await page.waitForTimeout(1000); await go('/admin/kbs'); await page.getByText('公开库发布', { exact: true }).click(); await confirm.waitFor();
    }
    await clickFor(confirm, 'POST', '/confirm');
    await page.getByRole('button', { name: '撤回', exact: true }).first().click();
    await page.getByPlaceholder('撤回原因（必填，入记录）').fill('走查');
    await clickFor(page.getByRole('button', { name: /确认撤回/ }), 'POST', '/withdraw');
    await page.getByText('撤回于').first().waitFor();
    await shot('kbs-publish');
  });

  const upPrice = async (k, first) => {
    const drawer = page.getByRole('complementary', { name: '导入价格表' });
    const [resp] = await Promise.all([
      page.waitForResponse((r) => r.url().includes('/api/prices/preview')),
      drawer.locator('input[type=file]').setInputFiles(xlsxFile('走查管材价格.xlsx', priceRows(k))),
    ]);
    if (!resp.ok()) throw new Error('预览 ' + resp.status() + ' ' + await resp.text());
    await drawer.getByText('前几条长这样').waitFor();
    if (first) await drawer.getByLabel('价格表名称').fill('走查管材' + tag);
    await drawer.locator('input[type=date]').fill(first ? '2026-11-01' : '2026-12-20');
    await shot(first ? 'prices-import' : 'prices-import-v2');
    await clickFor(drawer.getByRole('button', { name: /确认导入/ }), 'POST', '/api/prices/commit');
    await drawer.waitFor({ state: 'detached' });
  };
  await step('价格库：上传一张小价格表，查价、看详情', async () => {
    await go('/admin/prices');
    await page.getByRole('button', { name: '上传价格表' }).click();
    await upPrice(1, true);
    await page.getByLabel('查价格').fill('C276 管');
    await page.getByRole('cell', { name: 'GC-001' }).first().waitFor();
    await settle();
    await page.getByRole('cell', { name: 'GC-001' }).first().click();
    await page.getByText('价格详情').waitFor();
    await settle();
    if (await page.getByText('元/元').count()) throw new Error('计价单位多写了一个「元/」');
    await shot('prices');
  });
  await step('价格库：上传新版，看涨跌和历次版本', async () => {
    await page.getByRole('button', { name: '关掉' }).click();
    await page.getByRole('button', { name: '上传新版' }).first().click();
    await upPrice(1.1, false);
    await page.getByText(/↑10%/).first().waitFor();
    await page.getByRole('cell', { name: 'GC-001' }).first().click();
    await page.getByText('历次版本').waitFor();
    await shot('prices-history');
  });

  await step('元数据：词表新增、改别名、删除', async () => {
    await go('/admin/meta');
    for (const k of ['文档类别', '客户名称', '术语领域', '常用说法', '设备类型']) { await page.getByRole('button', { name: k, exact: true }).click(); await settle(page, 1500); await noError(); }
    await page.getByPlaceholder('新增取值').fill('走查釜' + tag);
    await page.getByPlaceholder(/^别名（可选/).fill('试验釜');
    await clickFor(page.getByRole('button', { name: '新增', exact: true }), 'POST', '/api/vocab/device_type');
    const row = page.locator('div', { has: page.getByText('走查釜' + tag, { exact: true }) }).last();
    await row.getByRole('button', { name: '改别名' }).click();
    await page.getByLabel(`走查釜${tag} 的别名`).fill('试验釜、小釜');
    await clickFor(page.getByRole('button', { name: '保存', exact: true }), 'PUT', '/api/vocab/items/');
    await page.getByText('别名：试验釜、小釜').waitFor();
    await shot('meta-vocab');
    await clickFor(row.getByRole('button', { name: '删除' }), 'DELETE', '/api/vocab/items/');
  });
  await step('元数据：术语新增、确认', async () => {
    await page.getByText('术语表', { exact: true }).click();
    await page.getByPlaceholder('中文').fill('走查缠绕垫' + tag);
    await page.getByPlaceholder('English').fill('spiral wound gasket');
    await page.getByPlaceholder('领域').fill('密封');
    await clickFor(page.getByRole('button', { name: /直接新增/ }), 'POST', '/api/terms');
    await page.getByText('走查缠绕垫' + tag).waitFor();
    for (const k of ['待确认', '已审定', '已驳回', '全部']) { await page.getByRole('button', { name: k, exact: true }).click(); await settle(page, 1500); }
    await noError();
    await shot('meta-terms');
  });
  const projectNo = 'WK-2026-' + tag.slice(-4);
  await step('元数据：台账登记、修改、批量修正', async () => {
    await page.getByText('项目台账', { exact: true }).click();
    await page.getByRole('button', { name: '登记新项目' }).click();
    await page.getByPlaceholder('项目编号').fill(projectNo);
    await page.getByPlaceholder('客户名称').fill('走查大学');
    await page.getByPlaceholder('型号').fill('CJF-5L');
    await page.getByPlaceholder('规模参数').fill('5 L，10 MPa');
    await page.getByPlaceholder('合同金额（元）').fill('128000');
    const sel = page.locator('form.card select').first();
    await sel.selectOption({ index: 1 });
    await clickFor(page.getByRole('button', { name: '保存', exact: true }), 'POST', /\/api\/projects$/);
    await page.getByText(projectNo).waitFor();
    await page.locator('div', { has: page.getByText(projectNo, { exact: true }) }).last().getByRole('button', { name: '编辑' }).click();
    await page.getByPlaceholder('规模参数').fill('5 L，12 MPa');
    await clickFor(page.getByRole('button', { name: '保存', exact: true }), 'PUT', '/api/projects/');
    await page.getByText('5 L，12 MPa').waitFor();
    await page.getByRole('button', { name: '批量修正元数据' }).click();
    const card = page.locator('.card', { hasText: '批量修正文档元数据' });
    await card.getByPlaceholder('客户').fill('没有这个客户');
    await card.locator('select').selectOption({ index: 1 });
    await card.getByRole('button', { name: '执行修正' }).click();
    await card.getByText('已修正 0 份').waitFor();
    await shot('meta-ledger');
  });
  await step('项目详情页', async () => { await go('/projects/' + projectNo); await page.getByText('走查大学').first().waitFor(); await shot('project-detail'); });

  await step('回答质量：答错的问题', async () => { await go('/admin/quality'); await noError(); await shot('quality-issues'); });
  await step('回答质量：测试题加一题、导入、跑一遍', async () => {
    await page.getByRole('tab', { name: '测试题与准确率' }).click();
    await page.getByRole('button', { name: '加一题' }).click();
    const dlg = page.getByRole('dialog', { name: '测试题' });
    await dlg.locator('textarea').fill('你好，釜用什么垫片？' + tag);
    await dlg.locator('.q-point input').fill('假模型');
    await clickFor(dlg.getByRole('button', { name: '存为测试题' }), 'POST', '/api/quality/eval/questions');
    await page.getByRole('button', { name: '导入题目' }).click();
    const imp = page.getByRole('dialog', { name: '导入题目' });
    await imp.locator('textarea').fill(`{"q": "导入的题${tag}", "expect_points": ["假模型|你好"], "dept": "技术部"}`);
    await clickFor(imp.getByRole('button', { name: '导入', exact: true }), 'POST', '/import');
    await page.getByText('导入的题' + tag).waitFor();
    await clickFor(page.getByRole('button', { name: '跑一遍' }), 'POST', '/api/quality/eval/runs');
    await page.getByRole('button', { name: '跑一遍' }).waitFor({ timeout: 40000 });
    await page.getByText('第一次跑，下次起和这次比。').waitFor({ timeout: 10000 });
    await page.getByRole('button', { name: new RegExp('导入的题' + tag) }).click();
    await page.getByText('这次查到').waitFor();
    await shot('quality-eval');
  });

  await step('自我改进', async () => { await go('/admin/evolve'); await noError();
    await page.getByRole('button', { name: '本月' }).waitFor();
    await page.waitForFunction(() => !document.body.innerText.includes('载入…'), null, { timeout: 8000 });
    await shot('evolve');
    for (const d of ['本周', '全部', '本月']) { await page.getByRole('button', { name: d, exact: true }).click(); await settle(page, 1200); }
    await clickFor(page.getByRole('button', { name: /现在找一遍改法/ }), 'POST', '/api/evolve/propose');
    await page.getByRole('tab', { name: '改动记录' }).click();
    await settle(); await noError(); await shot('evolve-history');
  });

  await step('技能管理：看一个、历史版本、试一试', async () => {
    await go('/admin/skills');
    await page.locator('.sk-row').first().waitFor();
    await page.locator('.sk-row').nth(2).click();
    await page.getByRole('button', { name: '历史版本' }).click();
    await page.locator('.sk-ver').first().click();
    await page.getByRole('dialog').getByRole('button', { name: '关闭' }).last().click();
    await shot('skills');
    await page.getByRole('button', { name: '试一试' }).click();
    const dlg = page.getByRole('dialog', { name: '试一试' });
    await dlg.locator('input').fill('你好');
    await dlg.getByRole('button', { name: '各答一遍' }).click();
    await dlg.getByText('我是假模型').nth(1).waitFor({ timeout: 40000 });
    await shot('skills-try');
    await dlg.getByRole('button', { name: '关闭' }).last().click();
  });
  await step('技能管理：新建、送审、启用、导出、删掉', async () => {
    await page.getByRole('button', { name: '新建技能' }).click();
    await page.getByPlaceholder('material-selection').fill('walk-' + tag);
    await page.getByPlaceholder('选材与耐腐蚀').fill('走查技能' + tag);
    await page.getByPlaceholder(/^客户问某种材料/).fill('走查时用，别的时候不用。');
    await clickFor(page.getByRole('button', { name: '保存并送审' }), 'POST', /\/api\/skills$/);
    await clickFor(page.getByRole('button', { name: '审核通过，启用' }), 'POST', '/status');
    await page.getByRole('button', { name: '停用' }).waitFor();
    const [dl] = await Promise.all([page.waitForEvent('download'), page.getByRole('button', { name: '导出' }).click()]);
    if (!dl.suggestedFilename().includes('walk-')) throw new Error('导出的文件名是 ' + dl.suggestedFilename());
    await shot('skills-edit');
    await clickFor(page.getByRole('button', { name: '删除' }), 'DELETE', '/api/skills/');
  });
  await step('技能管理：导入 SKILL.md（先检查）', async () => {
    await page.getByRole('button', { name: '导入 SKILL.md' }).click();
    const dlg = page.getByRole('dialog', { name: '导入技能' });
    await dlg.locator('input[type=file]').setInputFiles({ name: 'SKILL.md', mimeType: 'text/markdown', buffer: Buffer.from(`---\nname: imp-${tag}\ndescription: Use when testing.\nlicense: MIT\n---\n# Imported\n\nUse search_documents.\n`) });
    await dlg.getByText(/许可证 MIT/).waitFor();
    await shot('skills-import');
    await dlg.getByRole('checkbox').uncheck({ force: true }).catch(() => {});
    await clickFor(dlg.getByRole('button', { name: '导入为草稿' }), 'POST', '/api/skills/import');
    await dlg.waitFor({ state: 'detached' });
  });

  await step('国家目录：工艺、危化品搜索和改、易制爆易制毒', async () => {
    await go('/admin/hazard-data');
    await page.locator('.hzd-hd').first().click();
    await page.getByText('重点监控工艺参数').first().waitFor();
    await page.getByRole('button', { name: '修改' }).click();
    await clickFor(page.getByRole('button', { name: '存好' }), 'PUT', '/api/hazard-data/processes/');
    await shot('hazard-process');
    await page.getByRole('button', { name: '危险化学品目录' }).click();
    await page.getByLabel('搜危险化学品').fill('甲醇');
    await clickFor(page.getByRole('button', { name: '查', exact: true }), 'GET', 'q=%E7%94%B2%E9%86%87');
    await page.getByText('67-56-1').first().waitFor();
    await page.getByRole('button', { name: '改', exact: true }).first().click();
    await clickFor(page.getByRole('button', { name: '存好' }), 'PUT', '/api/hazard-data/chemicals/');
    await shot('hazard-chem');
    await page.getByRole('button', { name: '易制爆、易制毒' }).click();
    await page.getByText('易制毒化学品分类和品种目录').waitFor();
    await shot('hazard-controlled');
  });
  await step('PPT 模板', async () => { await go('/admin/ppt-templates'); await noError();
    const sw = page.getByRole('switch').first();
    // 自带的模板在后端启动一分半以后才自己导入：单跑这一部分时还没到，就点「现在导入」
    if (!await sw.count()) await page.getByRole('button', { name: '现在导入' }).click();
    for (let i = 0; i < 15 && !await sw.count(); i++) { await page.waitForTimeout(1000); await go('/admin/ppt-templates'); }
    await clickFor(sw, 'PATCH', '/api/ppt-templates/admin/');
    await settle();
    await clickFor(sw, 'PATCH', '/api/ppt-templates/admin/');
    await settle(); await shot('ppt-templates');
  });

  await step('用户：开通账号、更多菜单', async () => {
    await go('/admin/users');
    await page.getByRole('button', { name: '开通账号' }).click();
    const d = page.getByRole('complementary', { name: '开通账号' });
    await d.getByLabel('姓名').fill('走查新人').catch(async () => { await d.locator('input.inp').first().fill('走查新人'); });
    await d.getByPlaceholder('字母、数字').fill('new' + tag);
    await d.getByRole('button', { name: '生成' }).click();
    await shot('users-create');
    const selects = d.locator('select');
    for (let i = 0; i < await selects.count(); i++) if (!(await selects.nth(i).inputValue())) await selects.nth(i).selectOption({ index: 1 }).catch(() => {});
    await clickFor(d.getByRole('button', { name: '开通', exact: true }), 'POST', /\/api\/users$/);
    await page.getByPlaceholder('搜姓名、账号').fill('new' + tag);
    await page.getByRole('button', { name: '走查新人 的更多操作' }).click();
    await shot('users-menu');
    await page.keyboard.press('Escape');
  });
  await step('用户：组织架构建部门、职位、角色', async () => {
    await go('/admin/users');
    await page.getByRole('tab', { name: '组织架构' }).click();
    await page.getByRole('button', { name: '新建部门' }).click();
    await page.getByPlaceholder('部门名称，如 售前部').fill('走查部' + tag);
    await clickFor(page.getByRole('button', { name: '建好' }), 'POST', '/api/departments');
    await settle();
    await shot('users-org');
    await page.getByRole('tab', { name: '职位' }).click();
    await page.getByRole('button', { name: '新建职位' }).click();
    const side = page.locator('.ps-side, aside').last();
    await side.locator('input').first().fill('走查岗' + tag);
    const dept = side.locator('select').first();
    await dept.selectOption(await dept.locator('option', { hasText: '走查部' + tag }).getAttribute('value'));
    await clickFor(side.getByRole('button', { name: '保存', exact: true }), 'POST', '/api/positions');
    await settle();
    await shot('users-positions');
    await page.getByRole('tab', { name: '角色与功能权限' }).click();
    await page.getByRole('button', { name: '看谁在用' }).waitFor();
    await page.getByRole('button', { name: '看谁在用' }).click();
    await shot('users-roles');
  });
  await step('注册：员工自己注册 → 管理员在后台通过、驳回', async () => {
    const cfg = await call('GET', '/api/auth/options');
    if (!cfg.signup) await call('PUT', '/api/config', { token, json: { values: { 'auth.self_signup': 'on' } } });
    const anon = await w.fresh();
    for (const k of ['a', 'b']) {
      await anon.goto((process.env.SMOKE_BASE ?? 'http://localhost:5173') + '/register');
      await anon.locator('form').waitFor();
      const inp = anon.locator('form input');
      await inp.nth(0).fill('注册人' + k);
      await inp.nth(2).fill(`reg${k}${tag}`);
      await inp.nth(3).fill('Walk@12345z'); await inp.nth(4).fill('Walk@12345z');
      const opt = await anon.locator('form select option', { hasText: '走查岗' + tag }).first().getAttribute('value');
      await anon.locator('form select').selectOption(opt);
      if (k === 'a') await shot('register', anon);
      await clickFor(anon.getByRole('button', { name: '提交注册' }), 'POST', '/api/auth/signup', anon);
    }
    await settle(anon); await shot('register-done', anon);
    await go('/admin/users');
    await page.getByRole('tab', { name: /注册申请/ }).click();
    await page.getByText('注册人a').first().waitFor();
    await shot('signups');
    await page.getByRole('button', { name: '通过', exact: true }).first().click();
    await clickFor(page.locator('.dv-dlg').getByRole('button', { name: '通过', exact: true }), 'POST', '/approve');
    await page.locator('.dv-dlg').waitFor({ state: 'detached' });
    await page.getByRole('button', { name: '驳回', exact: true }).first().click();
    const dlg = page.locator('.dv-dlg');
    await dlg.locator('textarea, input').last().fill('走查驳回');
    await clickFor(dlg.getByRole('button', { name: '驳回', exact: true }), 'POST', '/reject');
    await settle(); await shot('signups-after');
  });

  await step('系统设置：每个页签', async () => {
    await go('/admin/settings');
    const tabs = page.getByRole('navigation', { name: '设置分区' }).getByRole('button');
    const names = await tabs.allInnerTexts();
    if (names.length < 5) throw new Error('左边只有 ' + names.length + ' 个分区');
    // 用户定的：不起作用的设置不摆
    for (const gone of ['向量、重排与解析', '切分与解析']) if (names.includes(gone)) throw new Error('「' + gone + '」不该还在');
    for (const [i, n] of names.entries()) { await tabs.nth(i).click(); await settle(); await page.getByText(/^载入/).first().waitFor({ state: 'hidden', timeout: 15000 }); await noError(); await shot('settings-' + (i + 1)); }
    return names.join('、');
  });
  await step('审计与统计', async () => {
    await go('/admin/audit'); await noError(); await shot('stats');
    await page.getByRole('tab', { name: '审计日志' }).click();
    await page.locator('table tbody tr').first().waitFor();
    await shot('audit');
  });
  await step('后台首页（有了数据以后）', async () => { await go('/admin'); await noError(); await page.screenshot(); await shot('home-after'); });

  return w.done();
}
