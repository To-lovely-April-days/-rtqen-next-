// 走查 · 全集团共用一套（自己就是总部）：直接往共享库传、案例录入到提交到审定都在这一套里走完，没有叫人去总部同步的话。
//   cd web && STACK_HQ=true node tests/smoke/stack.mjs node tests/smoke/walk.mjs hq
import { ADMIN, open, textFile, uniq } from './lib.mjs';

export default async function run() {
  const w = await open('hq');
  const { step, shot, go, call, clickFor, settle, noError } = w;
  const admin = await w.session(ADMIN);
  const p = admin.page, token = admin.token, tag = uniq();
  w.use(p);
  let shared;

  await step('知识库：共享库在这里直接维护，没有「共享库同步」', async () => {
    shared = (await call('GET', '/api/kbs', { token })).find((k) => k.tier === 'Shared');
    await go('/admin/kbs'); await noError(); await shot('kbs');
    await p.getByText('公开库发布', { exact: true }).waitFor();
    if (await p.getByText('共享库同步').count()) throw new Error('还有「共享库同步」');
    if (await p.getByText(/总部下发/).count()) throw new Error('还写着「总部下发」');
  });
  await step('资料管理：直接传进共享库、解析好、再彻底删掉', async () => {
    const name = `走查集团规范-${tag}`;
    await go('/admin/corpus');
    await p.getByRole('button', { name: '批量上传' }).click();
    await p.locator('input[type=file]').first().setInputFiles(textFile(name + '.txt', '集团统一规范：升压前先做气密试验。'));
    await p.locator('.kbms-box').click();
    await p.locator('.kbms-opt', { hasText: shared.name }).click();
    await p.keyboard.press('Escape');
    await shot('upload-shared');
    const [r] = await Promise.all([p.waitForResponse((x) => x.url().endsWith('/api/documents') && x.request().method() === 'POST'), p.getByRole('button', { name: '上传', exact: true }).click()]);
    if (!r.ok()) throw new Error('上传 ' + r.status() + ' ' + (await r.text()).slice(0, 200));
    let d;
    for (let i = 0; i < 40; i++) {
      d = (await call('GET', '/api/documents', { token })).find((x) => x.title.includes(name));
      if (d?.parseStatus === 'Parsed') break;
      if (d?.parseStatus === 'NotParsed') await call('POST', '/api/documents/parse', { token, json: { docIds: [d.id] } });
      await p.waitForTimeout(500);
    }
    if (d?.parseStatus !== 'Parsed' || d.kbId !== shared.id) throw new Error('没进共享库或没解析好：' + JSON.stringify(d));
    await go('/admin/corpus');
    await p.getByText(name).first().click();
    await clickFor(p.locator('.cp-side').getByRole('button', { name: '彻底删除' }), 'DELETE', '/api/documents/');
  });
  await step('案例：录入、提交、审定、并入共享库都在这一套里', async () => {
    const roles = await call('GET', '/api/roles', { token });
    const writer = roles.find((r) => r.permissions.includes('case.write') && r.code !== 'admin' && !r.permissions.includes('case.review'));
    const eng = await w.session(await w.newUser(token, writer.code, '走查工程师'));
    const e = eng.page; w.use(e);
    const what = '走查现象' + tag;
    const { id } = await call('POST', '/api/cases', { token: eng.token, json: { deviceModel: 'CJF-5L', alarmCode: 'E-17', phenomenon: what, causeAnalysis: '轴承磨损', steps: '1. 换轴承', result: '已解决' } });
    await e.goto(p.url().replace(/\/admin.*/, '/cases/' + id));
    await e.getByText('交给总部的审核人').waitFor();
    if (await e.getByText(/同步/).count()) throw new Error('还写着同步');
    await clickFor(e.getByRole('button', { name: '提交总部' }), 'POST', '/check-sensitive');
    await settle();
    const sure = e.getByRole('button', { name: '确认无泄漏，提交总部' });
    if (await sure.count()) await sure.click();
    await e.getByText('待总部审核').first().waitFor(); await shot('case-pending');
    const rev = await w.session(await w.newUser(token, 'hq_reviewer', '走查审核人'));
    const u = rev.page; w.use(u);
    await u.goto(p.url().replace(/\/admin.*/, '/review'));
    await u.getByText(what).first().click(); await settle(); await shot('review');
    if (await u.getByText(/随下次同步/).count()) throw new Error('还写着随下次同步');
    await clickFor(u.getByRole('button', { name: /^通过，入共享库/ }), 'POST', '/approve');
    w.use(e);
    await e.reload(); await e.getByText('已并入集团共享库').waitFor(); await shot('case-shared');
  });
  return w.done();
}
