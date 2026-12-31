// 文件里、模型回答里、网上查来的链接和 HTML，放进页面之前都从这里过一遍。
// 登录令牌在 localStorage 里：只要有一段别人写的脚本在本系统的页面里跑起来，就能拿走。

const LINK_OK = new Set(['http:', 'https:', 'mailto:']);

/** 能不能给人点。javascript:、data:、file: 这些一律不行；相对地址按当前页面算，照旧能点。 */
export function isSafeLink(url: string | null | undefined, base = typeof location === 'undefined' ? 'http://localhost/' : location.href): boolean {
  if (url == null) return false;
  // 用浏览器自己的解析来认协议：它会去掉开头的空格和中间的换行、制表符，自己写正则容易漏（java\nscript:）
  try { return LINK_OK.has(new URL(url, base).protocol); } catch { return false; }
}

/** 新窗口打开一个外面的网址；不是正经网址的不开。 */
export function openExternal(url: string): void {
  if (isSafeLink(url)) window.open(url, '_blank', 'noopener,noreferrer');
}

const TAGS = new Set(['b', 'strong', 'i', 'em', 'u', 's', 'sub', 'sup', 'br', 'span', 'div', 'p']);
const STYLES = new Set(['color', 'background', 'background-color', 'font-size', 'font-weight', 'font-style', 'text-align', 'line-height',
  'text-decoration', 'text-underline-style', 'text-effect', 'text-shadow', 'margin', 'padding']);

/** style 里只留管字的样子的那几项，值里不许有地址和引号。 */
function cleanStyle(attrs: string): string {
  const m = /\bstyle\s*=\s*(?:"([^"]*)"|'([^']*)')/i.exec(attrs);
  const kept = (m?.[1] ?? m?.[2] ?? '').split(';').map((d) => d.trim()).filter((d) => {
    const at = d.indexOf(':');
    return at > 0 && STYLES.has(d.slice(0, at).trim().toLowerCase()) && /^[\w\s.,#%()+-]*$/.test(d.slice(at + 1)) && !/url\s*\(/i.test(d);
  });
  return kept.length ? ` style="${kept.join(';')}"` : '';
}

/** 只留加粗、上下标、换行、字号颜色这几样排版标签（一个个重新拼出来，属性不照抄），其余的尖括号都当文字显示。 */
export function cleanHtml(html: string): string {
  const text = (s: string) => s.replace(/</g, '&lt;').replace(/>/g, '&gt;');
  let out = '';
  let last = 0;
  for (const m of html.matchAll(/<(\/?)([a-z]+)\b([^<>]*)>/gi)) {
    const tag = m[2].toLowerCase();
    if (!TAGS.has(tag)) continue;
    out += text(html.slice(last, m.index)) + (m[1] ? `</${tag}>` : `<${tag}${cleanStyle(m[3])}>`);
    last = m.index + m[0].length;
  }
  return out + text(html.slice(last));
}
