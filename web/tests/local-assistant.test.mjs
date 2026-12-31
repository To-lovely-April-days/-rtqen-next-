// 助手在这台电脑上干活：客户端的状态怎么认、每种情况显示什么能不能发、确认卡里看不见的字符（src/lib/local.ts）。
// 真的在浏览器里点的那一套在 smoke/walk-local.mjs。
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import vm from 'node:vm';
import { fileURLToPath } from 'node:url';
import ts from 'typescript';

const root = fileURLToPath(new URL('..', import.meta.url));
function load(rel) {
  const { outputText } = ts.transpileModule(readFileSync(root + 'src/' + rel, 'utf8'), { compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 } });
  const module = { exports: {} };
  new vm.Script(`(function (exports, module) {\n${outputText}\n})`).runInThisContext()(module.exports, module);
  return module.exports;
}
const L = load('lib/local.ts');
const T = load('lib/time.ts');

const raw = (more) => ({ api: 1, phase: 'ready', enabled: true, error: '', deviceId: 'dev-1', deviceName: '张工的电脑', folder: 'D:\\资料\\釜盖', download: null, ...more });
const st = (more) => L.readStatus(200, raw(more));
const view = (more) => L.localView({ inClient: true, state: st(), started: false, sess: null, skip: false, ...more });
const sess = { deviceId: 'dev-1', deviceName: '张工的电脑', folder: 'D:\\资料\\釜盖' };

test('状态：404、没有 api、api 太小都是客户端太旧；不认识的阶段不当成能用', () => {
  assert.equal(L.readStatus(404, null), 'old');
  assert.equal(L.readStatus(200, { running: true }), 'old');
  assert.equal(L.readStatus(200, raw({ api: 0 })), 'old');
  assert.equal(st().phase, 'ready');
  const odd = st({ phase: '以后加的' });
  assert.equal(odd.phase, 'failed');
  assert.equal(view({ state: odd }).blocked, true);
  assert.equal(view({ state: odd }).bar.act, undefined);      // 重试没有用，只说要更新
  assert.equal(view({ state: st({ phase: 'failed', error: '起不来' }) }).bar.act.cmd, 'enable');
});

test('多久问一次：正在变的时候每秒，其余 5 秒，太旧的不问', () => {
  for (const phase of ['downloading', 'verifying', 'starting', 'linking']) assert.equal(L.pollMs(st({ phase })), 1000, phase);
  for (const phase of ['off', 'need_download', 'ready', 'failed', 'signed_out']) assert.equal(L.pollMs(st({ phase })), 5000, phase);
  assert.equal(L.pollMs('old'), false);
});

test('浏览器里的新对话、服务器上的对话：什么都不多出来，也不拦', () => {
  const none = { chip: null, bar: null, blocked: false, away: false, sendId: null, menu: null };
  assert.deepEqual(view({ inClient: false, state: null }), none);
  assert.deepEqual(view({ inClient: false, state: null, started: true }), none);
  assert.deepEqual(view({ state: st({ phase: 'unsupported', enabled: false }) }), none);
});

test('刚打开、还没问清楚的那一小会儿：新对话先不发，不会悄悄在服务器上跑；问清楚了照旧', () => {
  assert.equal(view({ state: null, asking: true }).blocked, true);
  assert.equal(view({ inClient: false, state: null, asking: true }).blocked, true);
  assert.equal(view({ state: null, asking: true }).sendId, null);
  assert.equal(view({ inClient: false, state: null, asking: false }).blocked, false);
  assert.equal(view({ inClient: false, state: null, asking: true, started: true }).blocked, false);      // 服务器上的老对话不受影响
});

test('新对话：只有连上了、挑了文件夹才能发，带上这台电脑的编号；没好之前拦住，不改到服务器上', () => {
  const ok = view();
  assert.equal(ok.blocked, false); assert.equal(ok.sendId, 'dev-1'); assert.equal(ok.chip.text, '釜盖'); assert.match(ok.chip.title, /D:\\资料\\釜盖/);
  for (const phase of ['need_download', 'downloading', 'verifying', 'starting', 'linking', 'signed_out', 'failed']) {
    const v = view({ state: st({ phase }) });
    assert.equal(v.blocked, true, phase); assert.ok(v.bar, phase); assert.ok(v.chip, phase);
  }
  const noFolder = view({ state: st({ folder: '' }) });
  assert.equal(noFolder.blocked, true); assert.equal(noFolder.bar.act.cmd, 'folder');
  // 关着、点 × 去掉：在服务器上跑
  for (const v of [view({ state: st({ phase: 'off', enabled: false }) }), view({ skip: true })]) {
    assert.equal(v.blocked, false); assert.equal(v.sendId, null); assert.equal(v.chip, null); assert.equal(v.menu.on, false);
  }
  // 出了事停用的：话要看得到，但不拦
  const cut = view({ state: st({ phase: 'failed', enabled: false, error: '没问过就跑了命令' }) });
  assert.equal(cut.bar.title, '没问过就跑了命令'); assert.equal(cut.blocked, false); assert.equal(cut.sendId, null);
});

test('下载：大小以客户端报的为准，没报说约 65 MB', () => {
  assert.match(view({ state: st({ phase: 'need_download' }) }).bar.title, /约 65 MB/);
  assert.match(view({ state: st({ phase: 'need_download', download: { done: 0, total: 80 * 1048576 } }) }).bar.title, /约 80 MB/);
  const d = view({ state: st({ phase: 'downloading', download: { done: 20 * 1048576, total: 80 * 1048576 } }) }).bar;
  assert.equal(d.progress, 0.25); assert.equal(d.act.cmd, 'download/cancel');
});

test('开在电脑上的对话：别的电脑、浏览器里只能看；同一台没连着也不能发；连着才能发，而且不能换地方', () => {
  const at = (more) => view({ started: true, sess, ...more });
  const web = at({ inClient: false, state: null });
  assert.equal(web.blocked, true); assert.equal(web.bar.title, '这条对话在「张工的电脑」上，请在那台电脑的 RTQEN 里接着问');
  assert.equal(web.away, true); assert.equal(at({ state: st({ phase: 'linking' }) }).away, false);
  const other = at({ state: st({ deviceId: 'dev-2' }) });
  assert.equal(other.blocked, true); assert.equal(other.bar.title, web.bar.title);
  assert.equal(at({ state: 'old' }).bar.title, L.TOO_OLD);
  for (const phase of ['off', 'unsupported', 'need_download', 'starting', 'linking', 'failed']) assert.equal(at({ state: st({ phase }) }).blocked, true, phase);
  assert.equal(at({ state: null }).blocked, true);
  assert.equal(at({ state: st({ phase: 'linking' }) }).bar.title, '正在等这台电脑连上');
  const ok = at({});
  assert.equal(ok.blocked, false); assert.equal(ok.bar, null); assert.equal(ok.chip.fixed, true); assert.equal(ok.sendId, null);
  // 已经在服务器上开了的对话：开关能看到但不能拨
  assert.equal(view({ started: true }).menu.disabled, true); assert.equal(view({ started: true }).sendId, null);
});

test('确认卡的原文：看不见的、会改变显示顺序的字符写出来；换行、制表照旧', () => {
  assert.equal(L.visible('a\u202Eb'), 'a⟨U+202E⟩b');
  for (const c of ['\u0000', '\u0007', '\u001B', '\u007F', '\u0085', '\u00AD', '\u061C', '\u200B', '\u200F', '\u2028', '\u2029', '\u202A', '\u2060', '\u2066', '\u206F', '\uFEFF'])
    assert.match(L.visible('x' + c + 'y'), /^x⟨U\+[0-9A-F]{4}⟩y$/, c.charCodeAt(0).toString(16));
  // 不在上面那几段里的：空白字母、标签字符、变体选择符、不断行空格、盲文空白……
  for (const [c, code] of [['\u180E', '180E'], ['\u3164', '3164'], ['\uFFA0', 'FFA0'], ['\u115F', '115F'], ['\u034F', '034F'], ['\u2800', '2800'],
    ['\uFFF9', 'FFF9'], ['\uFE0F', 'FE0F'], ['\u{E0061}', 'E0061'], ['\u{E0100}', 'E0100'], ['\u00A0', '00A0'], ['\u2003', '2003'], ['\u202F', '202F']])
    assert.equal(L.visible('报价' + c + '.xlsx'), `报价⟨U+${code}⟩.xlsx`);
  assert.equal(L.visible('\u3000\u3000正文 一二'), '\u3000\u3000正文 一二');      // 中文段首的全角空格看得出来，照旧
  assert.equal(L.visible('a\tb\nc\r\nd'), 'a\tb\nc\nd');
  assert.equal(L.visible('echo ok\rrm -rf'), 'echo ok⟨U+000D⟩rm -rf');      // 单独的回车会在终端里盖掉前面的字
  assert.equal(L.visible('<b>中文 é 🙂</b>'), '<b>中文 é 🙂</b>');
  assert.equal(L.lineCount(L.visible('a\r\nb\nc')), 3);
  assert.equal(L.folderName('D:\\资料\\'), '资料'); assert.equal(L.folderName('/Users/x/工作'), '工作'); assert.equal(L.folderName('/'), '/');
});

test('时间：一律北京时间；没写时区的按 UTC；只有日期的不动', () => {
  assert.equal(T.formatDateTime('2026-12-31T20:05:09.123456'), '2027-01-01 04:05');
  assert.equal(T.formatDateTime('2026-12-31T20:05:09+00:00'), '2027-01-01 04:05');
  assert.equal(T.formatDateTime('2026-12-31T20:05:09+08:00'), '2026-12-31 20:05');
  assert.equal(T.formatDateTime('2026-12-31 20:05:09Z'), '2027-01-01 04:05');
  assert.equal(T.formatDate('2026-12-31T20:05:09'), '2027-01-01'); assert.equal(T.formatTime('2026-12-31T20:05:09'), '04:05');
  for (const f of [T.formatDate, T.formatDateTime]) assert.equal(f('2026-12-31'), '2026-12-31');
  assert.equal(T.formatDateTime(null), ''); assert.equal(T.formatDateTime('不是时间'), '不是时间');
});
