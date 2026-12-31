// 走查 · 别人写的脚本进不了页面：带脚本的 Excel、Word 在真页面里打开；回答里带脚本的图表、流程图、链接、网页。
// 坏文件里的脚本都去调 hit('名字')，跑起来了就记一笔；最后一笔都不能有。
// 用开发服务跑时没有内容安全策略，查的是界面自己挡没挡住；STACK_DIST=true 时再查一遍策略本身。
import { createServer } from 'node:http';
import JSZip from 'jszip';
import XLSX from 'xlsx';
import { ADMIN, BASE, open, uniq } from './lib.mjs';

const img = (n) => `<img src=x onerror=hit(${n})>`;
const XLS = 'application/vnd.ms-excel', X = 'application/vnd.openxmlformats-officedocument.';

/** 工作表名、单元格、链接都带脚本；xlsx 再把一格换成带脚本的富文本。 */
async function evilBook(type) {
  const ws = XLSX.utils.aoa_to_sheet([['表头', '"' + '>' + img(2)], ['点这里', '富文本'], ['官网', 3]]);
  ws.A2.l = { Target: 'javascript:hit(3)' };
  ws.A3.l = { Target: 'https://example.com/ok' };
  const wb = XLSX.utils.book_new();
  XLSX.utils.book_append_sheet(wb, ws, '">' + img(1));
  XLSX.utils.book_append_sheet(wb, XLSX.utils.aoa_to_sheet([['第二张表']]), '普通');
  const buf = XLSX.write(wb, { type: 'buffer', bookType: type === 'xls' ? 'biff8' : 'xlsx', bookSST: true });
  if (type === 'xls') return { name: '坏表.xls', mimeType: XLS, buffer: buf };
  const z = await JSZip.loadAsync(buf);
  const sst = await z.file('xl/sharedStrings.xml').async('string');
  const changed = sst.replace(/<si><t[^>]*>富文本<\/t><\/si>/, '<si><r><rPr><b/><sz val="11"/></rPr><t>粗的字</t></r><r><t>&lt;img src=x onerror=hit(4)&gt;</t></r></si>');
  if (changed === sst) throw new Error('富文本没换进去');
  z.file('xl/sharedStrings.xml', changed);
  return { name: '坏表.xlsx', mimeType: X + 'spreadsheetml.sheet', buffer: await z.generateAsync({ type: 'nodebuffer' }) };
}

/** 超链接是 javascript:，还嵌了一整段带脚本的网页。 */
async function evilDoc() {
  const z = new JSZip();
  const R = 'http://schemas.openxmlformats.org/officeDocument/2006/relationships', P = 'http://schemas.openxmlformats.org/package/2006';
  const head = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>';
  z.file('[Content_Types].xml', `${head}<Types xmlns="${P}/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/><Default Extension="html" ContentType="text/html"/><Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/></Types>`);
  z.file('_rels/.rels', `${head}<Relationships xmlns="${P}/relationships"><Relationship Id="rId1" Type="${R}/officeDocument" Target="word/document.xml"/></Relationships>`);
  z.file('word/_rels/document.xml.rels', `${head}<Relationships xmlns="${P}/relationships"><Relationship Id="rId1" Type="${R}/hyperlink" Target="javascript:hit(5)" TargetMode="External"/><Relationship Id="rId2" Type="${R}/hyperlink" Target="https://example.com/ok" TargetMode="External"/><Relationship Id="rId3" Type="${R}/aFChunk" Target="chunk.html"/></Relationships>`);
  z.file('word/chunk.html', '<html><body><p>嵌进来的一段</p><script>parent.hit(6)</script></body></html>');
  const link = (id, t) => `<w:p><w:hyperlink r:id="${id}"><w:r><w:t>${t}</w:t></w:r></w:hyperlink></w:p>`;
  z.file('word/document.xml', `${head}<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" xmlns:r="${R}"><w:body><w:p><w:r><w:t>高压釜说明第一段</w:t></w:r></w:p>${link('rId1', '点我看详情')}${link('rId2', '官网链接')}<w:altChunk r:id="rId3"/></w:body></w:document>`);
  return { name: '坏文档.docx', mimeType: X + 'wordprocessingml.document', buffer: await z.generateAsync({ type: 'nodebuffer' }) };
}

/** 一页的 PDF，写着 Hello。 */
function pdfFile(name) {
  const text = 'BT /F1 24 Tf 40 100 Td (Hello) Tj ET';
  const objs = ['<</Type/Catalog/Pages 2 0 R>>', '<</Type/Pages/Kids[3 0 R]/Count 1>>',
    '<</Type/Page/Parent 2 0 R/MediaBox[0 0 300 200]/Contents 4 0 R/Resources<</Font<</F1 5 0 R>>>>>>', `<</Length ${text.length}>>stream\n${text}\nendstream`, '<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>'];
  let out = '%PDF-1.4\n';
  const at = objs.map((o, i) => { const p = out.length; out += `${i + 1} 0 obj${o}endobj\n`; return p; });
  const x = out.length;
  out += `xref\n0 6\n0000000000 65535 f \n${at.map((p) => String(p).padStart(10, '0') + ' 00000 n \n').join('')}trailer<</Size 6/Root 1 0 R>>\nstartxref\n${x}\n%%EOF`;
  return { name, mimeType: 'application/pdf', buffer: Buffer.from(out, 'latin1') };
}

export default async function run() {
  const w = await open('safe', { expected: /^Blocked script execution in 'about:srcdoc' because the document's frame is sandboxed/ });
  const { step, shot, go, call, settle } = w;
  const admin = await w.session(ADMIN);
  const p = admin.page;
  w.use(p);
  const hits = [];
  await admin.ctx.exposeBinding('hit', (_s, n) => { hits.push(n); });
  const clean = async () => { await p.waitForTimeout(400); if (hits.length) throw new Error('文件或回答里的脚本跑起来了：' + [...new Set(hits.splice(0))].join('、')); };
  const input = p.locator('textarea.composer-input').first();
  const say = async (md) => {
    await go('/chat'); await input.waitFor();
    await input.fill(`照着说 <<<${md}\n\n说完了。>>>`);
    await p.locator('.composer-send').first().click();
    await p.locator('.chat-assistant').getByText('说完了').first().waitFor({ timeout: 60000 });
    await p.locator('.composer-stop').waitFor({ state: 'detached', timeout: 60000 });
  };
  /** 对话里传一个附件，点开在右边预览。 */
  const attach = async (file) => {
    await go('/chat'); await input.waitFor();
    await p.locator('input[type=file][accept]').first().setInputFiles([file]);
    await p.locator('.att').first().waitFor();
    await p.waitForFunction(() => document.querySelectorAll('.att-uploading, .att-parsing').length === 0, null, { timeout: 20000 });
    await input.fill('你好'); await p.locator('.composer-send').first().click();
    await p.getByText('我是假模型').first().waitFor({ timeout: 60000 });
    await p.locator('.composer-stop').waitFor({ state: 'detached', timeout: 60000 });
    await p.locator('button.sess-file', { hasText: file.name }).click();
    return p.getByRole('complementary', { name: '预览' });
  };
  /** 资料夹里传一份，点开预览。 */
  const drive = async (file) => {
    await go('/files');
    await p.locator('input[type=file][multiple]').first().setInputFiles(file);
    const d = p.getByRole('dialog', { name: /^上传 1 个文件/ });
    await p.waitForFunction(() => document.querySelector('[role=dialog] select[aria-label="密级"]')?.value);
    await d.getByRole('button', { name: /上传 1 个文件/ }).click();
    await p.locator('.dv-row', { hasText: file.name }).click();
    await p.locator('.dv-thumb').click();
    return p.locator('.modal-box.pv');
  };
  const corpus = async (file) => {
    const kb = (await call('GET', '/api/kbs', { token: admin.token })).find((k) => k.tier === 'Private');
    const d = await call('POST', '/api/documents', { token: admin.token, multipart: { file: { ...file, name: uniq() + file.name }, kbIds: kb.id, classification: 'Internal' } });
    await go(`/admin/corpus/${d.docId}/preview`);
  };

  for (const type of ['xls', 'xlsx']) {
    await step(`带脚本的 .${type}：打开、点链接，脚本不跑；字照样看得到`, async () => {
      const book = await evilBook(type);
      const pane = type === 'xls' ? await drive(book) : await attach(book);   // 对话不收老格式，从资料夹里开
      const sheet = pane.locator('.fv-sheet');
      await sheet.getByText('点这里').click();
      await clean();
      if (await sheet.locator('img').count()) throw new Error('表格里多出了图片标签');
      const hrefs = await sheet.locator('a').evaluateAll((as) => as.map((a) => a.getAttribute('href')));
      if (hrefs.join() !== 'https://example.com/ok') throw new Error('链接不对：' + hrefs.join());
      if (type === 'xlsx' && await sheet.locator('b', { hasText: '粗的字' }).count() !== 1) throw new Error('富文本的加粗没了');
      await shot(type);
      await pane.getByRole('button', { name: '普通', exact: true }).click();
      await sheet.getByText('第二张表').waitFor();
    });
  }
  const checkDoc = async (root) => {
    await root.getByText('高压釜说明第一段').waitFor();
    await root.frameLocator('iframe').getByText('嵌进来的一段').waitFor();
    await root.getByText('点我看详情').click();
    await clean();
    if (await root.locator('a[href^="javascript"]').count()) throw new Error('还留着 javascript: 链接');
    if (await root.locator('a[href="https://example.com/ok"]').count() !== 1) throw new Error('正常的链接没了');
  };
  await step('带脚本的 .docx：对话里的预览', async () => { await checkDoc((await attach(await evilDoc())).locator('.fv-doc')); await shot('docx'); });
  await step('带脚本的 .docx：语料对照预览', async () => { await corpus(await evilDoc()); await checkDoc(p.locator('.docx-wrapper').locator('..')); await shot('docx-corpus'); });
  await step('PDF：语料对照预览画得出来（后台脚本能用）', async () => {
    await corpus(pdfFile('一页.pdf'));
    await p.waitForFunction(() => { const c = document.querySelector('canvas'); return c && c.getContext('2d').getImageData(0, 0, c.width, c.height).data.some((v, i) => i % 4 === 0 && v < 90); }, null, { timeout: 10000 });
    await shot('pdf-corpus');
  });

  await step('回答里带脚本的链接、流程图、公式、SVG、代码', async () => {
    await say(`[点我](javascript:hit(10)) ${img(11)}\n\n$\\href{javascript:hit(12)}{x^2}$\n\n`
      + '```mermaid\n%%{init: {"securityLevel": "loose"}}%%\ngraph LR; A["' + img(13) + '甲"]-->B[乙]\nclick B "javascript:hit(14)"\n```\n\n'
      + '```svg\n<svg xmlns="http://www.w3.org/2000/svg" width="90" height="30" onload="parent.hit(15)"><script>parent.hit(16)</script><text y="20">图</text></svg>\n```\n\n'
      + '```js\n// ' + img(17) + '\n```');
    await p.locator('.rv-mermaid svg').first().waitFor({ timeout: 15000 });
    await p.locator('.rv-mermaid .node').last().click();
    await p.locator('.prose').getByText('点我').first().click();
    await clean(); await shot('answer');
  });
  await step('回答里引用的外站图片照常显示；指向这台电脑自己的不去取', async () => {
    const png = Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==', 'base64');
    const got = [];
    const site = createServer((q, r) => { got.push(q.url); r.setHeader('Content-Type', 'image/png'); r.end(png); });
    await new Promise((r) => site.listen(0, '127.0.0.1', r));
    // 假的外站：由浏览器自己答，不真的上网（内容安全策略照样管）
    await p.route('http://pictures.example/**', (r) => r.fulfill({ contentType: 'image/png', body: png }));
    const here = `127.0.0.1:${site.address().port}`;
    try {
      await say(`![外站的图](http://pictures.example/a.png)\n\n![本机的图](http://${here}/prose.png)\n\n`
        + `\`\`\`mermaid\nflowchart LR\nA@{ img: "http://${here}/mermaid.png", label: "甲", w: 60, h: 60 }\n\`\`\`\n\n`
        + `\`\`\`echarts\n${JSON.stringify({ xAxis: { data: ['甲'] }, yAxis: {}, series: [{ type: 'line', symbolSize: 20, symbol: `image://http://${here}/chart.png`, data: [5] }] })}\n\`\`\``);
      await p.waitForFunction(() => document.querySelector('.prose img[alt="外站的图"]')?.naturalWidth > 0, null, { timeout: 8000 });
      await p.locator('.rv-echart canvas').first().waitFor({ timeout: 15000 });
      await p.locator('.prose').getByText('本机的图').first().waitFor();
      await p.getByText('没有画，下面是源码').waitFor();
      await p.waitForTimeout(800);
      if (got.length) throw new Error('去取了这台电脑上别的端口：' + got.join('、'));
      await shot('images');
    } finally { site.close(); await p.unroute('http://pictures.example/**'); }
  });
  await step('回答里带脚本的图表：移上去、点标题', async () => {
    await say('```echarts\n' + JSON.stringify({
      title: { text: '标题标题', link: 'javascript:hit(20)', target: 'self', left: 0, top: 0 },
      tooltip: { trigger: 'item', position: 'top', formatter: '{b}<br/>' + img(21) }, xAxis: { data: ['甲'] }, yAxis: {},
      toolbox: { feature: { dataView: { lang: [img(22), '关闭', '刷新'] } } },
      series: [{ type: 'bar', barWidth: '90%', data: [{ value: 5, itemStyle: { color: 'red"><img src=x onerror=hit(23)>' } }] }],
    }) + '\n```');
    const chart = p.locator('.rv-echart canvas').first();
    await chart.waitFor({ timeout: 15000 });
    await p.waitForTimeout(500);
    await chart.scrollIntoViewIfNeeded();
    const { width, height } = await chart.boundingBox();
    await chart.hover({ position: { x: width / 2, y: height * 0.6 } });
    await p.locator('.rv-echart').getByText('甲').first().waitFor();   // 提示框出来了
    await chart.click({ position: { x: 40, y: 14 } });             // 标题上的链接
    await chart.click({ position: { x: width - 23, y: 25 } });     // 工具栏的「数据视图」
    await p.locator('.rv-echart').getByText('关闭').waitFor();
    await clean(); await shot('chart');
  });
  await step('网页预览：脚本能跑、常用库能用，但碰不到本系统', async () => {
    await say('```html\n<!doctype html><html><head><script src="https://unpkg.com/vue@3/dist/vue.global.js"></script></head><body><div id="app">{{ t }}</div><p id="o"></p><button onclick="this.textContent=\'点过了\'">按钮</button>'
      + '<script>Vue.createApp({ data: () => ({ t: "库能用" }) }).mount("#app");\nlet r; try { r = parent.localStorage.length + "漏了" } catch { r = "碰不到" } document.getElementById("o").textContent = r; try { parent.hit(30) } catch {}</script></body></html>\n```');
    const pane = p.getByRole('complementary', { name: '预览' });
    const look = async (f) => { await f.getByText('库能用').waitFor(); await f.getByText('碰不到').waitFor(); await f.getByRole('button', { name: '按钮' }).click(); await f.getByText('点过了').waitFor(); };
    await look(pane.frameLocator('iframe'));
    await pane.getByRole('button', { name: '刷新' }).click();
    await look(pane.frameLocator('iframe'));
    const [pop] = await Promise.all([admin.ctx.waitForEvent('page'), pane.getByRole('button', { name: '新窗口打开' }).click()]);
    await look(pop.frameLocator('iframe'));
    await pop.close();
    await clean(); await shot('html');
  });
  await step('预览用的空页：直接打开、别的页面递东西进去，都不干', async () => {
    const other = await admin.ctx.newPage();
    await other.goto(BASE + '/preview-frame.html');
    await other.evaluate(() => postMessage({ rtqenPreview: 'show', html: '<b>进来了</b>' }, '*'));
    await other.waitForTimeout(300);
    if (await other.getByText('进来了').count()) throw new Error('不在沙箱里也照样显示了');
    await other.close();
  });

  const res = await p.goto(BASE + '/profile');
  const csp = res.headers()['content-security-policy'];
  if (csp) await step('浏览器自己写「从门户进来」的标记：内网这边去掉了', async () => {
    await call('POST', '/api/auth/login', { json: ADMIN, headers: { 'X-Rtqen-Entry': 'portal' } });   // 没去掉的话管理员会登不进来
    const again = await call('POST', '/api/auth/login', { json: ADMIN });
    await admin.ctx.addInitScript((t) => { if (window === window.top) localStorage.setItem('ht.token', t); }, again.token);
  });
  if (csp) await step('内容安全策略：万一混进来了，直接写的、外站的脚本浏览器也不跑', async () => {
    // 另开一页试：这里本来就要引出策略的报错，不算进控制台报错里
    const t = await admin.ctx.newPage();
    await t.goto(BASE + '/profile');
    const blocked = await t.evaluate(async () => {
      const seen = [];
      document.addEventListener('securitypolicyviolation', (e) => seen.push(e.effectiveDirective));
      const d = document.createElement('div');
      d.innerHTML = '<img src="/no-such" onerror="hit(40)"><a href="javascript:hit(41)">x</a>';
      document.body.append(d); d.querySelector('a').click();
      const s = document.createElement('script'); s.textContent = 'hit(42)'; document.body.append(s);
      const f = document.createElement('script'); f.src = 'https://example.com/a.js'; document.body.append(f);
      const fr = document.createElement('iframe'); fr.srcdoc = '<script>parent.hit(43)</scr' + 'ipt>'; document.body.append(fr);
      await new Promise((r) => setTimeout(r, 1500));
      return seen;
    });
    await t.close();
    await clean();
    const n = (x) => blocked.filter((b) => b === x).length;
    if (n('script-src-attr') < 1 || n('script-src-elem') < 3) throw new Error('拦下来的不够：' + blocked.join('、'));
    return '拦下 ' + blocked.join('、');
  });
  await settle();
  return w.done();
}
