// 上传时「密级」和「放进哪个资料库」怎么定：后台上传窗口、员工上传窗口、资料夹上传窗口都用这里的，
// 单独放一个文件是为了能不开浏览器就测（tests/upload-choice.test.mjs）。

/** 三档密级：存的值、界面上的叫法。 */
export const LEVELS: [string, string][] = [['Confidential', '机密'], ['Internal', '内部'], ['Public', '公开']];

/** /api/my-files/context 里和密级有关的两项。 */
export interface LevelContext { defaultClassification?: string; classifications?: string[] }

/** 密级这一格现在该是什么。
 * picked：用户自己选的（没动过是 null）；ctx：服务器给的默认值和这个人能选的档（还没拿到是 undefined）；
 * restrict：只让选这个人看得到的档（员工是，后台不是）。
 * 返回的 value 是空字符串就表示「还没定」：默认值还没拿到、或者拿不到，这时不能替用户决定，要他自己选了才能传。
 * 默认值一律听服务器的（系统设置里的「上传默认密级」），界面自己不写死。 */
export function chosenLevel(picked: string | null, ctx: LevelContext | undefined, restrict: boolean): { value: string; levels: [string, string][] } {
  const allowed = restrict ? ctx?.classifications : undefined;
  const levels = allowed ? LEVELS.filter(([v]) => allowed.includes(v)) : LEVELS;
  // 老后端不给默认值：员工按「内部」，后台让人自己选
  const value = picked ?? ctx?.defaultClassification ?? (restrict && ctx ? 'Internal' : '');
  return { value: levels.some(([v]) => v === value) ? value : '', levels };
}

/** 资料夹上传一个文件时，表单里除了文件本身还要带哪些项。
 * 换新版本（replaceId）时不带「谁能查到」「资料库」「密级」：新版本沿用旧版的。
 * 资料类型、客户这些不在上传时填，所以这里没有。 */
export function driveFields(opts: {
  folderId: string | null; replaceId?: string; asCopy?: boolean;
  visibility?: string; shareDeptIds?: string[]; kbId?: string; classification?: string;
}): [string, string][] {
  const out: [string, string][] = [];
  if (opts.folderId) out.push(['folderId', opts.folderId]);
  if (opts.replaceId) out.push(['replaceId', opts.replaceId]);
  out.push(['asCopy', opts.asCopy ? 'true' : 'false']);
  if (opts.replaceId) return out;
  if (opts.visibility) out.push(['visibility', opts.visibility]);
  for (const id of opts.shareDeptIds ?? []) out.push(['shareDeptIds', id]);
  if (opts.kbId) out.push(['kbIds', opts.kbId]);
  if (opts.classification) out.push(['classification', opts.classification]);
  return out;
}
