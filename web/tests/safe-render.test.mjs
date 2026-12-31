// 文件和模型回答里带的脚本不能进页面：表格预览、图表配置、链接（src/lib/safe.ts、sheetHtml.ts、components/code/chartOption.ts），
// 以及 nginx 发的内容安全策略。真的在浏览器里打开的那一套在 smoke/walk-safe.mjs。
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import vm from 'node:vm';
import { dirname, join, normalize } from 'node:path';
import { fileURLToPath } from 'node:url';
import ts from 'typescript';
import XLSX from 'xlsx';
import { inlineHashes } from '../scripts/check-csp.mjs';

const root = fileURLToPath(new URL('..', import.meta.url));
const read = (rel) => readFileSync(root + rel, 'utf8');
const opened = [];
const window = { open: (...a) => { opened.push(a); } };
function load(rel) {
  const { outputText } = ts.transpileModule(read('src/' + rel), { compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 } });
  const module = { exports: {} };
  const require = (p) => load(normalize(join(dirname(rel), p)) + '.ts');
  new vm.Script(`(function (exports, module, require) {\n${outputText}\n})`).runInNewContext({ URL, window })(module.exports, module, require);
  return module.exports;
}
const { cleanHtml, isSafeLink, openExternal } = load('lib/safe.ts');
const { sheetHtml } = load('lib/sheetHtml.ts');
const { safeChartOption } = load('components/code/chartOption.ts');
const plain = (x) => JSON.parse(JSON.stringify(x));
const EVIL = '"><img src=x onerror=hit(1)>';

test('链接：只有 http、https、mailto 和相对地址能点', () => {
  for (const u of ['https://a.com/x?y=1', 'http://a.com', 'mailto:a@b.com', '#书签', '附件.xlsx']) assert.equal(isSafeLink(u), true, u);
  for (const u of ['javascript:alert(1)', ' JavaScript:alert(1)', 'java\nscript:alert(1)', '\u0001javascript:alert(1)', 'data:text/html,<script>', 'vbscript:x', 'file:///etc/passwd', null]) assert.equal(isSafeLink(u), false, String(u));
  openExternal('javascript:alert(1)'); assert.equal(opened.length, 0);
  openExternal('https://a.com/'); assert.equal(opened.length, 1);
});

test('排版标签留着，别的尖括号当文字', () => {
  assert.equal(cleanHtml('<span style="font-size:11pt;"><b>10<sup>3</sup></b></span><br/>x'), '<span style="font-size:11pt"><b>10<sup>3</sup></b></span><br>x');
  assert.equal(cleanHtml('<img src=x onerror=hit(1)>'), '&lt;img src=x onerror=hit(1)&gt;');
  assert.equal(cleanHtml('<b onclick="hit(1)" style="background:url(//x);position:fixed;color:red">x</b>'), '<b style="color:red">x</b>');
  assert.equal(cleanHtml('<5 ℃ 且 >3 &lt;'), '&lt;5 ℃ 且 &gt;3 &lt;');
});

test('表格预览：工作表名、单元格、数字格式、链接、富文本里的脚本都进不了页面', () => {
  const ws = {
    '!ref': 'A1:F1',
    A1: { t: 's', v: EVIL, w: EVIL }, B1: { t: 'n', v: 1, w: '1', z: EVIL },
    C1: { t: 's', v: '点我', w: '点我', l: { Target: 'javascript:hit(1)' } }, D1: { t: 's', v: '官网', w: '官网', l: { Target: 'https://a.com/?a=1&b="2"' } },
    E1: { t: 's', v: 'x', w: 'x', h: '<b>粗</b><img src=x onerror=hit(1)>' }, F1: { t: 's', v: '一\n二', w: '一\n二' },
  };
  assert.match(XLSX.utils.sheet_to_html(ws, { id: 'sh-' + EVIL }), /<img src=x onerror/);   // 原来用的那个函数确实不行
  const html = sheetHtml(ws, XLSX.utils);
  assert.equal(html, '<table><tr><td>&quot;&gt;&lt;img src=x onerror=hit(1)&gt;</td><td>1</td><td>点我</td>'
    + '<td><a href="https://a.com/?a=1&amp;b=&quot;2&quot;">官网</a></td><td><b>粗</b>&lt;img src=x onerror=hit(1)&gt;</td><td>一<br>二</td></tr></table>');
});

test('表格预览：合并的格子、数字和日期的显示、空表，和原来画的一样', () => {
  const ws = XLSX.utils.aoa_to_sheet([['标题', null, 1], ['a', 'b', 0.5], ['c', 'd', new Date(Date.UTC(2026, 0, 2))]]);
  ws['!merges'] = [{ s: { r: 0, c: 0 }, e: { r: 0, c: 1 } }, { s: { r: 1, c: 0 }, e: { r: 2, c: 0 } }];
  ws.C2.z = '0%';
  const old = XLSX.utils.sheet_to_html(ws, { header: '', footer: '' }).replace(/ (id|data-[tvz]|xml:space)="[^"]*"/g, '');
  assert.equal(sheetHtml(ws, XLSX.utils), old);
  assert.equal(sheetHtml({}, XLSX.utils), '<table></table>');
});

test('文件预览不再用 sheet_to_html', () => {
  assert.doesNotMatch(read('src/components/FileView.tsx'), /sheet_to_html/);
});

test('图表配置：提示框、工具栏里的 HTML 和 javascript: 链接去掉，别的不动', () => {
  const o = plain(safeChartOption({
    title: { text: '<甲>', link: 'javascript:hit(1)', sublink: 'https://a.com/' },
    tooltip: { formatter: '{b}<br/><img src=x onerror=hit(1)>', borderColor: 'red"><img src=x onerror=hit(1)>' },
    toolbox: { feature: { dataView: { lang: ['<img src=x onerror=hit(1)>', '关', '刷新'] } } },
    color: ['#c00', 'red"><img src=x onerror=hit(1)>'],
    series: [{ type: 'bar', data: [1, { value: 2, tooltip: '<img src=x onerror=hit(1)>', itemStyle: { color: 'red"><img onerror=hit(1)>' } }] }],
  }));
  assert.deepEqual(o, {
    title: { text: '<甲>', sublink: 'https://a.com/' },
    tooltip: { formatter: '{b}<br>&lt;img src=x onerror=hit(1)&gt;' },
    toolbox: { feature: { dataView: { lang: ['&lt;img src=x onerror=hit(1)&gt;', '关', '刷新'] } } },
    color: ['#c00'],
    series: [{ type: 'bar', data: [1, { value: 2, tooltip: '&lt;img src=x onerror=hit(1)&gt;', itemStyle: {} }] }],
  });
});

test('内容安全策略：不许直接写的脚本和外站脚本；页面里自带的那两段对得上；自己写了 add_header 的地方没漏', () => {
  const conf = read('nginx.conf.template');
  const csp = /set \$csp "([^"]+)"/.exec(conf)[1];
  const script = csp.split('; ').find((d) => d.startsWith('script-src '));
  assert.doesNotMatch(script, /unsafe-inline|'unsafe-eval'|https?:|\*|data:|blob:/);
  const want = [...inlineHashes(read('index.html')), ...inlineHashes(read('public/guide.html'))];
  assert.deepEqual([...script.matchAll(/'sha256-[^']+'/g)].map((m) => m[0]).sort(), want.sort());
  const icons = [...read('src/pages/admin/SettingsPage.tsx').matchAll(/iconUrl: '(https:\/\/[^/']+)/g)].map((m) => m[1]);
  assert.deepEqual([...new Set(icons)].sort(), csp.split('; ').find((d) => d.startsWith('img-src ')).match(/https:\/\/\S+/g).sort());   // 设置页的图标都放行，别的外站图片一个不放
  for (const c of [conf, read('../portal/nginx.conf.template')]) {
    assert.match(c, /\n {4}add_header Content-Security-Policy \$csp always;/);
    assert.match(/location = \/index\.html \{([^}]*)\}/.exec(c)[1], /add_header Content-Security-Policy \$csp always;/);
  }
  assert.match(/location = \/preview-frame\.html \{([^}]*)\}/.exec(conf)[1], /"sandbox (?!.*allow-same-origin)/);
});

test('从门户进来的标记：门户写上，内网去掉浏览器自己带来的', () => {
  assert.match(read('../portal/nginx.conf.template'), /\n {4}proxy_set_header X-Rtqen-Entry portal;/);
  assert.match(read('nginx.conf.template'), /location \/api\/ \{[^}]*(?:\$\{API_TARGET\}[^}]*)proxy_set_header X-Rtqen-Entry "";/);
  // 门户的 location 里写了一条 proxy_set_header，外面那几条就全不继承
  for (const m of read('../portal/nginx.conf.template').matchAll(/\n {4}location [^{]*\{([\s\S]*?)\n {4}\}/g)) assert.doesNotMatch(m[1], /^\s*proxy_set_header/m);
});
