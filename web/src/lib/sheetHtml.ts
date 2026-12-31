// Excel 的一张表 → 预览用的表格 HTML。
//
// 不用 XLSX.utils.sheet_to_html：它（0.18.5）把工作表名、单元格原文（data-v）、数字格式（data-z）、链接地址
// 原样拼进属性里，富文本单元格的字也不转义。别人做一份表，写上 "><img src=x onerror=…>，一打开预览脚本就跑了。
// 这里自己拼：字都转义，链接只留 http、https、mailto，不带用不着的属性；画出来的样子和原来一样。
import type { CellObject, WorkSheet } from 'xlsx';
import { cleanHtml, isSafeLink } from './safe';

type Utils = Pick<typeof import('xlsx').utils, 'decode_range' | 'encode_cell' | 'format_cell'>;

const esc = (s: string) => s.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');

function cellHtml(cell: CellObject | undefined, utils: Utils): string {
  if (!cell || cell.v == null) return '';
  // h 是富文本（一格里有的字加粗、有的字上标）；没有就用显示出来的那串字
  const html = cell.h ? cleanHtml(cell.h) : esc(cell.w || utils.format_cell(cell) || '').replace(/\r\n|\n/g, '<br>');
  const to = cell.l?.Target;
  // # 开头的是表里跳来跳去的，预览里没地方跳
  return to && !to.startsWith('#') && isSafeLink(to) ? `<a href="${esc(to)}">${html}</a>` : html;
}

export function sheetHtml(ws: WorkSheet, utils: Utils): string {
  if (!ws['!ref']) return '<table></table>';   // 空表
  const range = utils.decode_range(ws['!ref']);
  const merges = ws['!merges'] ?? [];
  let out = '<table>';
  for (let r = range.s.r; r <= range.e.r; r++) {
    out += '<tr>';
    for (let c = range.s.c; c <= range.e.c; c++) {
      const m = merges.find((x) => x.s.r <= r && r <= x.e.r && x.s.c <= c && c <= x.e.c);
      if (m && (m.s.r !== r || m.s.c !== c)) continue;   // 合并的格子只画左上角那一个
      const rows = m ? m.e.r - m.s.r + 1 : 1;
      const cols = m ? m.e.c - m.s.c + 1 : 1;
      out += `<td${rows > 1 ? ` rowspan="${rows}"` : ''}${cols > 1 ? ` colspan="${cols}"` : ''}>`
        + cellHtml(ws[utils.encode_cell({ r, c })] as CellObject | undefined, utils) + '</td>';
    }
    out += '</tr>';
  }
  return out + '</table>';
}
