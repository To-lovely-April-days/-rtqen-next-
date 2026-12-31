// 上传时密级和资料库怎么定（src/lib/uploadChoice.ts），以及三个上传窗口里不该再出现的东西。
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import vm from 'node:vm';
import ts from 'typescript';

const src = (rel) => readFileSync(new URL('../src/' + rel, import.meta.url), 'utf8');
function load(rel) {
  const { outputText } = ts.transpileModule(src(rel), { compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 } });
  const module = { exports: {} };
  new vm.Script(`(function (exports, module) {\n${outputText}\n})`).runInNewContext({})(module.exports, module);
  return module.exports;
}
const { chosenLevel, driveFields } = load('lib/uploadChoice.ts');
const plain = (x) => JSON.parse(JSON.stringify(x));

test('后台上传：默认密级听服务器的，不是写死的「内部」', () => {
  const r = chosenLevel(null, { defaultClassification: 'Confidential', classifications: ['Confidential', 'Internal', 'Public'] }, false);
  assert.equal(r.value, 'Confidential');
  assert.equal(r.levels.length, 3);
});

test('后台上传：默认值还没拿到或拿不到时是空的，要人自己选', () => {
  assert.equal(chosenLevel(null, undefined, false).value, '');
  assert.equal(chosenLevel(null, {}, false).value, '');
  assert.equal(chosenLevel('Public', undefined, false).value, 'Public');
});

test('后台上传：三档都能选，不受自己能看到哪几档限制', () => {
  const r = chosenLevel(null, { defaultClassification: 'Internal', classifications: ['Internal', 'Public'] }, false);
  assert.deepEqual(plain(r.levels.map(([v]) => v)), ['Confidential', 'Internal', 'Public']);
});

test('员工上传：只能选自己看得到的档；自己选了就用自己选的', () => {
  const ctx = { defaultClassification: 'Internal', classifications: ['Internal', 'Public'] };
  const r = chosenLevel(null, ctx, true);
  assert.equal(r.value, 'Internal');
  assert.deepEqual(plain(r.levels.map(([v]) => v)), ['Internal', 'Public']);
  assert.equal(chosenLevel('Public', ctx, true).value, 'Public');
  // 选了一个不让选的档：不算数
  assert.equal(chosenLevel('Confidential', ctx, true).value, '');
});

test('员工上传：老后端不给默认值时按「内部」；还没拿到时先空着', () => {
  assert.equal(chosenLevel(null, {}, true).value, 'Internal');
  assert.equal(chosenLevel(null, undefined, true).value, '');
});

test('资料夹上传：带上资料库和密级，不带资料类型和客户', () => {
  const f = plain(driveFields({ folderId: 'f1', visibility: 'Departments', shareDeptIds: ['d1', 'd2'], kbId: 'kb1', classification: 'Confidential' }));
  assert.deepEqual(f, [['folderId', 'f1'], ['asCopy', 'false'], ['visibility', 'Departments'], ['shareDeptIds', 'd1'], ['shareDeptIds', 'd2'], ['kbIds', 'kb1'], ['classification', 'Confidential']]);
  assert.ok(!f.some(([k]) => /category|customer/i.test(k)));
});

test('资料夹上传：没选就不带，让服务器用默认的', () => {
  assert.deepEqual(plain(driveFields({ folderId: null })), [['asCopy', 'false']]);
});

test('资料夹上传：换新版本时沿用旧版的资料库、密级和范围', () => {
  const f = plain(driveFields({ folderId: 'f1', replaceId: 'old', visibility: 'Company', kbId: 'kb1', classification: 'Public' }));
  assert.deepEqual(f, [['folderId', 'f1'], ['replaceId', 'old'], ['asCopy', 'false']]);
});

// ── 下面几条看的是源码文字：上传窗口里不该再有的东西 ──
/** 从 start 开始、到下一个顶层 function / 文件末尾为止的那一段。 */
function block(text, start) {
  const i = text.indexOf(start);
  assert.ok(i >= 0, '找不到 ' + start);
  const j = text.indexOf('\nfunction ', i + start.length);
  return text.slice(i, j < 0 ? text.length : j);
}

test('资料夹的上传窗口：没有资料类型和客户，有资料库和密级', () => {
  const dlg = block(src('pages/files/FilesPage.tsx'), 'function UploadDialog(');
  for (const gone of ['资料类型', '客户', 'docCategory', 'customerName', 'categories']) assert.ok(!dlg.includes(gone), '上传窗口里还有 ' + gone);
  assert.ok(dlg.includes('放进哪个资料库'));
  assert.ok(dlg.includes('密级'));
  assert.ok(dlg.includes('/api/my-files/context'));
});

test('资料夹上传：传完不再另外去改资料类型', () => {
  const page = src('pages/files/FilesPage.tsx');
  const i = page.indexOf('const startUpload = ');
  const up = page.slice(i, page.indexOf('const onDrop = ', i));
  assert.ok(up.length > 200);
  assert.ok(!up.includes('docCategory') && !up.includes('patch('), '上传过程里还在改资料类型');
  assert.ok(src('pages/files/driveUpload.ts').includes('driveFields(opts)'));
});

test('后台和员工的上传窗口：密级默认值不写死，老的信息表字段都没有', () => {
  const modal = src('pages/admin/UploadModal.tsx');
  assert.ok(modal.includes('chosenLevel(levelPick, ctxQ.data, staff)'));
  assert.ok(!/\?\?\s*'Internal'/.test(modal), '窗口里还写死了默认「内部」');
  assert.ok(!/enabled:\s*staff/.test(modal), '后台模式没去问默认密级');
  for (const gone of ['customerName', 'deviceType', 'docCategory', 'projectNo', 'chunkStrategy', 'customerRequests']) assert.ok(!modal.includes(gone), '窗口里还有 ' + gone);
});
