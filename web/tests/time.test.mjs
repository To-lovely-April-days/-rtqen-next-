// 页面上的时间一律是北京时间（src/lib/time.ts；门户那份是 portal/src/time.ts）。
import assert from 'node:assert/strict';
import { readdirSync, readFileSync } from 'node:fs';
import test from 'node:test';
import vm from 'node:vm';
import ts from 'typescript';

process.env.TZ = 'America/New_York';   // 电脑设成别的时区也要显示北京时间
const read = (rel) => readFileSync(new URL('../' + rel, import.meta.url), 'utf8');
function load(rel, NowDate = Date) {
  const { outputText } = ts.transpileModule(read(rel), { compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 } });
  const module = { exports: {} };
  new vm.Script(`(function (exports, module, Date) {\n${outputText}\n})`).runInThisContext()(module.exports, module, NowDate);
  return module.exports;
}
/** 把「现在」定在某一刻。 */
const at = (now) => class extends Date { constructor(...a) { super(...(a.length ? a : [now])); } static now() { return Date.parse(now); } };
const t = load('src/lib/time.ts', at('2026-12-31T16:05:09Z'));   // 北京时间 2027-01-01 00:05

test('UTC 换成北京时间，跨天、跨年都对', () => {
  for (const iso of ['2026-12-31T16:05:09Z', '2026-12-31T16:05:09.123456+00:00', '2026-12-31T16:05:09', '2027-01-01T00:05:09+08:00']) {
    assert.equal(t.formatDateTime(iso), '2027-01-01 00:05', iso);
    assert.equal(t.formatDate(iso), '2027-01-01', iso);
    assert.equal(t.formatSeconds(iso), '2027-01-01 00:05:09', iso);
    assert.equal(t.formatShort(iso, '/'), '01/01 00:05', iso);
  }
  assert.equal(t.formatCnDay('2026-12-31T16:05:09Z', ''), '1月1日');
});

test('只有日期的不挪；空的、看不懂的不出错', () => {
  assert.equal(t.formatDateTime('2026-12-31'), '2026-12-31');
  assert.equal(t.formatDate('2026-12-31'), '2026-12-31');
  assert.equal(t.formatMonthDay('2026-12-31', '/'), '12/31');
  assert.equal(t.formatDateTime(null), '');
  assert.equal(t.relativeTime('不是时间', () => 'x'), '');
});

test('今天、昨天按北京时间的日子算', () => {
  assert.equal(t.today(), '2027-01-01');
  const older = (iso) => t.formatDate(iso);
  assert.equal(t.relativeTime('2026-12-31T16:00:00Z', older), '今天 00:00');
  assert.equal(t.relativeTime('2026-12-31T15:59:00Z', older), '昨天 23:59');
  assert.equal(t.relativeTime('2026-12-30T15:59:00Z', older), '2026-12-30');
  assert.equal(t.daysAgo('2026-12-29'), 3);
  assert.equal(t.addDays('2026-12-31', 1), '2027-01-01');
  assert.equal(t.weekday('2027-01-01'), 5);
});

test('门户：同样是北京时间', () => {
  const { beijingTime } = load('../portal/src/time.ts');
  assert.equal(beijingTime('2026-12-31T16:05:09+00:00'), '2027-01-01 00:05');
  assert.equal(beijingTime('2026-12-31T16:05:09'), '2027-01-01 00:05');
});

test('页面里不再有自己切时间串、按电脑时区拼时间的写法', () => {
  // 对话那几页（chat）归别人改，桌宠按人坐在电脑前的钟点说话，都不在这里查
  const skip = /^(lib\/time\.ts|pages\/chat\/|components\/pet\/)/;
  const bad = [];
  for (const f of readdirSync(new URL('../src/', import.meta.url), { recursive: true }).map(String)) {
    if (!/\.tsx?$/.test(f) || skip.test(f)) continue;
    read('src/' + f).split('\n').forEach((line, i) => {
      if (/\.replace\('T', ' '\)|(?:[aA]t|iso|[tT]ime)\??\.slice\((?:0|5), ?(?:10|16|19)\)|\.get(?:Hours|Minutes|Date|Month|FullYear|Day|TimezoneOffset)\(|toLocale(?:Date|Time)String|toDateString|toTimeString/.test(line)) bad.push(`${f}:${i + 1}`);
    });
  }
  assert.deepEqual(bad, []);
  assert.doesNotMatch(read('../portal/src/App.tsx'), /\.replace\('T', ' '\)|\.getHours\(/);
});
