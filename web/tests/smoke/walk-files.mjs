// 走查 · 资料夹和审批：建文件夹、上传、改谁能查到、分享给部门、换新版、删了再找回；部门主管审批；只开资料夹的 /drive。
import { ADMIN, open, textFile, uniq, xlsxFile } from './lib.mjs';

export default async function run() {
  const w = await open('files');
  const { step, shot, go, call, clickFor, settle, noError } = w;
  const admin = await w.session(ADMIN);
  const tag = uniq();
  // 一个部门、一个主管、一个组员
  const dept = await call('POST', '/api/departments', { token: admin.token, json: { name: '资料部' + tag, parentId: null } });
  const head = await w.newUser(admin.token, 'presales', '走查主管');
  const staff = await w.newUser(admin.token, 'presales', '走查组员');
  for (const u of [head, staff]) await call('PUT', '/api/departments/members/' + u.id, { token: admin.token, json: { departmentId: dept.id } });
  await call('PUT', `/api/departments/${dept.id}/head`, { token: admin.token, json: { userId: head.id } });
  const s = await w.session(staff);
  const h = await w.session(head);
  const p = s.page;
  w.use(p);
  const dlg = (name) => p.getByRole('dialog', { name });
  const upload = async (name, text) => {
    await p.locator('input[type=file][multiple]').first().setInputFiles(xlsxFile(name, [['部位', '说明'], ['釜盖', text]]));
    const d = dlg(/^上传 1 个文件/);
    await d.waitFor();
    await p.waitForFunction(() => document.querySelector('[role=dialog] select[aria-label="密级"]')?.value);
    return d;
  };
  const f1 = `密封手册-${tag}.xlsx`;

  await step('资料夹：新建文件夹、改名、进去', async () => {
    await go('/files');
    await p.getByRole('button', { name: '新建资料夹' }).first().click();
    await dlg('新建文件夹').locator('input').fill('走查文件夹');
    await clickFor(dlg('新建文件夹').getByRole('button', { name: '建好' }), 'POST', '/api/drive/folders');
    const row = p.locator('.dv-row', { hasText: '走查文件夹' }).first();
    await row.getByRole('button', { name: '修改名称' }).click();
    await dlg('文件夹改名').locator('input').fill('走查文件夹二');
    await clickFor(dlg('文件夹改名').getByRole('button', { name: '改名' }), 'PATCH', '/api/drive/folders/');
    await p.locator('.dv-row', { hasText: '走查文件夹二' }).first().click();
    await p.getByRole('heading', { name: /走查文件夹二/ }).waitFor();
    await shot('folder');
  });
  await step('资料夹：上传', async () => {
    const d = await upload(f1, '高压釜密封手册：金属缠绕垫片。');
    await shot('upload-dialog');
    await clickFor(d.getByRole('button', { name: /上传 1 个文件/ }), 'POST', '/api/drive/files');
    await p.locator('.dv-row', { hasText: f1 }).waitFor();
    await settle(); await shot('uploaded');
    await p.locator('.dv-toast').getByRole('button', { name: '关掉' }).click();
  });
  await step('资料夹：没分享的主管看不到', async () => {
    const people = await call('GET', '/api/drive/people', { token: h.token });
    const him = people.groups.flatMap((g) => g.people).find((x) => x.name === s.name) ?? people.groups.flatMap((g) => g.people)[0];
    const seen = await call('GET', `/api/drive/${him.id}/folders`, { token: h.token });
    if (seen.length) throw new Error('主管看到了没分享的文件夹：' + JSON.stringify(seen));
    await p.locator('.dv-row', { hasText: f1 }).getByText('仅自己').waitFor();
  });
  await step('资料夹：改谁能查到（全公司）', async () => {
    await p.locator('.dv-row', { hasText: f1 }).click();
    const side = p.getByRole('complementary').filter({ hasText: '文件详情' });
    await side.getByRole('button', { name: '改', exact: true }).last().click();
    const d = p.getByRole('dialog').last();
    await shot('scope');
    await d.getByRole('button', { name: /全公司/ }).click();
    await d.getByText(/审核通过，同事才看得到/).waitFor(); await shot('scope-share');
    await clickFor(d.getByRole('button', { name: '确定' }), 'PATCH', '/api/drive/files/');
    await side.getByText('现在只有你自己；通过后：全公司').waitFor();
    await settle(); await shot('detail');
  });
  await step('资料夹：预览、下载', async () => {
    const side = p.getByRole('complementary').filter({ hasText: '文件详情' });
    await side.getByRole('button', { name: '预览' }).last().click();
    await p.getByText('金属缠绕垫片').first().waitFor();
    await shot('preview');
    await p.keyboard.press('Escape');
    const close = p.getByRole('button', { name: /^关闭/ });
    if (await p.locator('.modal-mask').count() > 0) await close.last().click();
    await p.locator('.modal-mask').waitFor({ state: 'detached' });
    const [dl] = await Promise.all([p.waitForEvent('download'), side.getByRole('button', { name: '下载' }).click()]);
    if (dl.suggestedFilename() !== f1) throw new Error('下载下来叫 ' + dl.suggestedFilename());
  });
  await step('主管：审批页通过、驳回', async () => {
    await call('POST', '/api/my-files', { token: s.token, multipart: { file: textFile(`要驳回-${tag}.txt`, '这份写错了客户名。'), kbIds: (await call('GET', '/api/my-files/context', { token: s.token })).kbs[0].id, classification: 'Internal' } });
    w.use(h.page);
    await go('/approvals');
    await h.page.getByText(`密封手册-${tag}`).first().waitFor();
    await shot('approvals');
    const row = (t) => h.page.locator('tr', { hasText: t });
    await row(`要驳回-${tag}`).getByRole('button', { name: '驳回' }).click();
    await h.page.getByPlaceholder(/^补充说明/).fill('客户名写错了');
    await shot('approvals-reject');
    await clickFor(h.page.getByRole('button', { name: '驳回', exact: true }).last(), 'POST', '/api/approvals/files/reject');
    await settle();
    await clickFor(row(`密封手册-${tag}`).getByRole('button', { name: '通过', exact: true }), 'POST', '/api/approvals/files/approve');
    await settle();
    await h.page.getByRole('tab', { name: /新增客户申请/ }).click(); await settle(); await noError(); await shot('approvals-customers');
    await h.page.getByRole('tab', { name: /我处理过的/ }).click();
    await h.page.getByText('客户名写错了').first().waitFor();
    await shot('approvals-history');
  });
  await step('审批：管理员直接新增客户', async () => {
    w.use(admin.page);
    await go('/approvals');
    await admin.page.getByRole('tab', { name: /新增客户申请/ }).click();
    await admin.page.getByPlaceholder('直接新增客户名称').fill('走查客户公司' + tag);
    await clickFor(admin.page.getByRole('button', { name: '新增', exact: true }), 'POST', '/api/approvals/customers');
    await admin.page.getByText(/加进客户名单/).waitFor();
  });
  await step('主管：资料夹里看到同事分享的、待我审核、同事的资料夹', async () => {
    w.use(h.page);
    await go('/files');
    await h.page.locator('.dv-tr-b', { hasText: '全公司共享' }).click();
    await h.page.getByText(f1).first().waitFor();
    await h.page.getByText(f1).first().click();
    await settle(); await noError(); await shot('shared');
    await h.page.locator('.dv-tr-b[data-guide=review]').click();
    await settle(); await noError(); await shot('queue');
  });
  await step('资料夹：同名上传成新版本、另存一份', async () => {
    w.use(p);
    await go('/files');
    await p.locator('.dv-row', { hasText: '走查文件夹二' }).first().click();
    await p.locator('.dv-row', { hasText: f1 }).waitFor();
    for (const how of ['作为新版本', '另存一份']) {
      const d = await upload(f1, '高压釜密封手册 ' + how);
      await d.getByRole('button', { name: /上传 1 个文件/ }).click();
      const c = dlg('已经有同名文件');
      await c.waitFor();
      if (how === '作为新版本') await shot('conflict');
      await clickFor(c.getByRole('button', { name: how }), 'POST', '/api/drive/files');
      await settle();
      await p.locator('.dv-toast').getByRole('button', { name: '关掉' }).click();
    }
    await p.getByText('第 2 版').first().waitFor();
    await shot('versions');
  });
  await step('资料夹：移动、大图标、搜索', async () => {
    const copy = p.locator('.dv-row', { hasText: '(2)' }).first();
    await copy.click();
    await p.getByRole('complementary').getByRole('button', { name: '移动' }).click();
    const d = p.getByRole('dialog').last();
    await d.getByRole('button', { name: /最外层/ }).click();
    await clickFor(d.getByRole('button', { name: '挪到这里' }), 'PATCH', '/api/drive/files/');
    await p.getByRole('button', { name: '大图标' }).click(); await settle(); await shot('grid');
    await p.getByRole('button', { name: '列表' }).click();
    await p.getByPlaceholder('请输入搜索内容').fill('密封手册');
    await p.locator('.dv-row', { hasText: '(2)' }).first().waitFor();
    await settle(); await shot('search');
    await p.getByPlaceholder('请输入搜索内容').fill('');
  });
  await step('资料夹：删掉、最近删除里找回、彻底删除', async () => {
    await go('/files');
    const row = p.locator('.dv-row', { hasText: '(2)' }).first();
    await row.getByRole('button', { name: '删除文件' }).click();
    await clickFor(p.getByRole('dialog').getByRole('button', { name: '删除', exact: true }), 'DELETE', '/api/drive/files/');
    await p.locator('.dv-tr-b', { hasText: '最近删除' }).click();
    const t = p.locator('.dv-row.trash', { hasText: '(2)' }).first();
    await t.waitFor(); await shot('trash');
    await clickFor(t.getByRole('button', { name: '找回' }), 'POST', '/restore');
    await t.waitFor({ state: 'detached' });
    await go('/files');
    await row.waitFor();
    await row.getByRole('checkbox').check();
    await p.getByRole('button', { name: '批量删除' }).click();
    await clickFor(p.getByRole('dialog').getByRole('button', { name: '删除', exact: true }), 'DELETE', '/api/drive/files/');
    await p.locator('.dv-tr-b', { hasText: '最近删除' }).click();
    await clickFor(p.locator('.dv-row.trash', { hasText: '(2)' }).first().getByRole('button', { name: '彻底删除' }), 'DELETE', '/api/drive/trash/');
  });
  await step('资料夹：删文件夹', async () => {
    await go('/files');
    await p.locator('.dv-row', { hasText: '走查文件夹二' }).first().getByRole('button', { name: '删除', exact: true }).click();
    await clickFor(p.getByRole('dialog').getByRole('button', { name: '删除', exact: true }), 'DELETE', '/api/drive/folders/');
    await settle(); await noError();
  });
  await step('只开资料夹的入口 /drive', async () => { await go('/drive'); await noError(); await shot('drive'); await go('/drive/profile'); await noError(); await shot('drive-profile'); });
  return w.done();
}
