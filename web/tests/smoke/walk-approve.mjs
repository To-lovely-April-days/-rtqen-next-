// 走查 · 单独一套环境（STACK_MODE=approve STACK_HQ=true）：每个工具都先问「让不让用」的卡；总部审定案例。
import { randomUUID } from 'node:crypto';
import { ADMIN, open, uniq } from './lib.mjs';

export default async function run() {
  const w = await open('approve');
  const { step, shot, go, call, clickFor, settle } = w;
  const admin = await w.session(ADMIN);
  const p = admin.page;
  w.use(p);
  const askFor = async (command) => {
    await go('/chat');
    await p.locator('textarea.composer-input').first().fill(`调工具 shell ${JSON.stringify({ command })}`);
    await p.locator('.composer-send').first().click();
    const card = p.locator('.ask-card:not(.done)');
    await card.waitFor({ timeout: 60000 });
    return card;
  };
  const answer = async (card, name) => {
    const n = await p.locator('.chat-assistant').count();
    await card.getByRole('radio', { name }).click();
    await card.getByRole('button', { name: '确认并继续' }).click();
    await p.locator('.chat-assistant').nth(n).getByText('结果在上面').waitFor({ timeout: 60000 });
    await p.locator('.composer-stop').waitFor({ state: 'detached', timeout: 30000 });
  };
  await step('让不让用这个工具：允许，接着做完', async () => {
    const card = await askFor('echo walk-ok');
    await shot('card');
    await answer(card, /允许这一次/);
    await shot('allowed');
  });
  await step('让不让用这个工具：不允许', async () => {
    const card = await askFor('echo walk-no');
    const names = (await card.getByRole('radio').allInnerTexts()).map((x) => x.split('\n')[0]);
    await answer(card, /^这次不允许/);
    await shot('denied');
    return names.join('、');
  });
  await step('重新打开，答过的卡还在', async () => {
    await go('/chat');
    await p.locator('.tk-row').first().click();
    await p.getByText(/^你的回答：/).first().waitFor();
    await settle(); await shot('history');
  });
  await step('审定案例：修改后通过、驳回', async () => {
    const tag = uniq(), key = 'walk-accept-token-0001';
    await call('PUT', '/api/config', { token: admin.token, json: { values: { 'sync.accept_token': key } } });
    for (const n of ['一', '二']) {
      await call('POST', '/api/sync/cases', { headers: { 'X-Sync-Token': key }, json: { caseId: randomUUID(), caseNo: `FC-${tag}-${n}`, sourceCompany: '北京分公司', submitterName: '李工', deviceModel: 'CJF-5L', alarmCode: 'E-17', phenomenon: '交上来的现象' + n, causeAnalysis: '轴承磨损', steps: '1. 换轴承', result: '已解决', createdAt: new Date().toISOString() } });
    }
    const u = (await w.session(await w.newUser(admin.token, 'hq_reviewer', '走查审核人'))).page;
    w.use(u);
    await go('/review');
    await u.getByText('交上来的现象一').first().click();
    await shot('review');
    await u.getByRole('button', { name: '修改后通过' }).click();
    await clickFor(u.getByRole('button', { name: '以修改后版本通过' }), 'POST', '/approve');
    await u.getByText('交上来的现象二').first().click();
    await u.getByRole('button', { name: '驳回', exact: true }).click();
    await u.getByPlaceholder(/^写清楚哪里不对/).fill('走查驳回');
    await clickFor(u.getByRole('button', { name: '确认驳回' }), 'POST', '/reject');
    await u.getByText('没有待审核的案例').waitFor();
    await shot('review-after');
  });
  return w.done();
}
