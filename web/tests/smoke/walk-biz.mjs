// 走查 · 业务页：案例、报修工单、个人中心和记忆。
import { ADMIN, open, uniq } from './lib.mjs';

export default async function run() {
  const w = await open('biz');
  const { step, shot, go, call, clickFor, settle, noError } = w;
  const admin = await w.session(ADMIN);
  const tag = uniq();
  const s = await w.session(await w.newUser(admin.token, 'aftersales', '走查售后'));
  const p = s.page;
  w.use(p);
  const model = 'WK-' + tag.slice(-5);
  let caseId = '';

  await step('案例：录入', async () => {
    await go('/cases');
    await p.getByRole('button', { name: '录入案例' }).click();
    await p.getByText('新建故障案例').waitFor();
    await p.getByPlaceholder('如 CJF-5L').fill(model);
    await p.getByPlaceholder('如 E-17').fill('E-17');
    await p.getByPlaceholder(/^现场表现/).fill('搅拌停机，报 E-17，重启后十分钟再报。联系 13800138000');
    await p.getByPlaceholder(/^同一报警代码/).fill('磁力耦合轴承磨损。');
    await p.getByPlaceholder(/^1\. …/).fill('1. 断电\n2. 换轴承');
    await p.getByPlaceholder(/^名称、规格/).fill('MC-5L-B × 1 套');
    await p.getByPlaceholder('预防建议、保养提示等').fill('半年查一次');
    await p.getByText('还没有已录入的案例').waitFor();
    await shot('case-new');
    await clickFor(p.getByRole('button', { name: '保存并生效' }), 'POST', /\/api\/cases$/);
    await p.waitForURL(/\/cases\/[0-9a-f-]{36}$/);
    caseId = p.url().split('/').pop();
    await p.getByText('半年查一次').waitFor();
    await shot('case-detail');
  });
  await step('案例：提交前检测 → 编辑', async () => {
    await clickFor(p.getByRole('button', { name: '提交总部' }), 'POST', '/check-sensitive');
    await p.getByText('提交前检测').waitFor();
    await shot('case-sensitive');
    await p.getByRole('button', { name: '返回修改' }).click();
    await p.getByPlaceholder(/^现场表现/).fill('搅拌停机，报 E-17，重启后十分钟再报。');
    await clickFor(p.getByRole('button', { name: '保存并生效' }), 'PUT', '/api/cases/');
    await p.waitForURL(/\/cases\/[0-9a-f-]{36}$/);
  });
  await step('案例：检索、排序、右边详情', async () => {
    await go('/cases');
    await p.getByPlaceholder('如：搅拌 停机').fill('搅拌');
    await p.getByRole('button', { name: '检索' }).click();
    await p.getByRole('button', { name: '时间', exact: true }).click();
    await p.locator('tr', { hasText: model }).last().click();
    await p.getByText('打开完整案例').waitFor();
    await shot('cases');
  });

  await step('报修工单：受理、更新状态、发给客户', async () => {
    const no = 'C' + tag.slice(-5), dev = 'D' + tag;
    await call('POST', '/api/customer-devices', { token: admin.token, json: { customerNo: no, deviceNo: dev, model: 'CJF-5L' } });
    const cust = await w.newUser(admin.token, 'customer', '走查客户', { kind: 'Customer', customerNo: no });
    const cl = await w.session(cust);
    await call('POST', '/api/customer/tickets', { token: cl.token, json: { deviceNo: dev, description: '釜盖漏气' + tag, contact: '王工 13900000000' } });
    await go('/tickets');
    await p.getByText('釜盖漏气' + tag).first().click();
    await clickFor(p.getByRole('button', { name: '受理（指派给我）' }), 'POST', '/assign');
    await p.getByText('处理人 走查售后').first().waitFor();
    await p.locator('form select').selectOption('InProgress');
    await p.getByPlaceholder(/^追加记录/).fill('已联系客户，明天上门');
    await p.getByRole('checkbox').check();
    await clickFor(p.getByRole('button', { name: '更新', exact: true }), 'POST', '/status');
    await p.getByText('客户可见').waitFor();
    await shot('tickets');
    for (const v of ['Resolved', 'InProgress', '']) { await p.locator('select').first().selectOption(v); await settle(p, 1500); }
    await noError();
  });

  await step('个人中心：信息、操作记录、导出', async () => {
    await go('/profile');
    await noError();
    const [dl] = await Promise.all([p.waitForEvent('download'), p.getByRole('button', { name: '导出 CSV' }).click()]);
    await shot('profile');
    return dl.suggestedFilename();
  });
  await step('个人中心：记忆加、改、删、开关', async () => {
    const box = p.locator('#memory');
    await box.getByPlaceholder('如：报价一律按含税价写').fill('报价按含税价写');
    await clickFor(box.getByRole('button', { name: '添加' }), 'POST', '/api/profile/memories');
    await box.getByText('报价按含税价写').waitFor();
    await box.getByRole('button', { name: '改', exact: true }).click();
    await box.locator('form.mem-edit input').first().fill('报价按未税价写');
    await clickFor(box.getByRole('button', { name: '保存' }), 'PUT', '/api/profile/memories/');
    await box.getByText('报价按未税价写').waitFor();
    await shot('memories');
    await clickFor(box.getByRole('switch'), 'PUT', '/api/profile/memories/enabled');
    await box.getByText('现在已关闭').waitFor();
    await clickFor(box.getByRole('switch'), 'PUT', '/api/profile/memories/enabled');
    await clickFor(box.getByRole('button', { name: '删', exact: true }), 'DELETE', '/api/profile/memories/');
  });
  return w.done();
}
