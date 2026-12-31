// 谁能查到：几种范围的叫法和图标。资料夹和后台「资料管理」共用。
import { ApiError } from '../../lib/api';
import type { DocVisibility } from '../../lib/types';

export interface Share { v: DocVisibility; ids: string[]; names: string[] }

const VIS: Record<DocVisibility, [string, string]> = {
  Owner: ['仅自己', '没分享，只有上传的人自己能看'],
  Department: ['本部门', '上传人所在部门的人都能查'],
  Departments: ['指定部门', '选的几个部门（含它们下面的部门）都能查'],
  Company: ['全公司', '所有员工按密级都能查（客户门户看不到）'],
};
export const SCOPE_ICON: Record<DocVisibility, string> = { Owner: 'lock', Department: 'users', Departments: 'share', Company: 'globe' };
export function scopeText(v: DocVisibility, names: string[] = []) {
  if (v !== 'Departments') return VIS[v][0];
  if (names.length === 0) return '指定部门';
  return names.length <= 2 ? names.join('、') : `${names[0]} 等 ${names.length} 个部门`;
}
export const errText = (e: unknown, fallback: string) => (e instanceof ApiError ? e.message : fallback);
