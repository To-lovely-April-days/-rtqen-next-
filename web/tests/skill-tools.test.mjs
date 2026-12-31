// 技能编辑：正文里提到的工具名，带不带「steward__」前缀都认；助手没有的要报出来。
import test from 'node:test';
import assert from 'node:assert/strict';
import { bareTool, unknownTools } from '../src/pages/admin/skills/types.ts';

const known = ['load_skill', 'steward__search_knowledge', 'steward__query_projects'];

test('去掉前缀', () => {
  assert.equal(bareTool('steward__query_projects'), 'query_projects');
  assert.equal(bareTool('load_skill'), 'load_skill');
});

test('带前缀、不带前缀都算有这个工具', () => {
  assert.deepEqual(unknownTools('先用 steward__search_knowledge，再用 query_projects 查', known), []);
});

test('老名字、写错的名字报出来，代码块里的不算', () => {
  assert.deepEqual(unknownTools('用 search_documents 查\n```\nmy_var = 1\n```', known), ['search_documents']);
});
