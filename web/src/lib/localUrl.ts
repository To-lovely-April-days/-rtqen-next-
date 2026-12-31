// 回答里的图片：外站的照常显示，只有指向这台电脑自己的不加载。
// 在 RTQEN 客户端里，界面就开在 127.0.0.1 上，浏览器的 cookie 不分端口：加载 http://127.0.0.1:别的端口/ 的图，
// 会把客户端认人的暗号一起交给听着那个端口的程序。

/** 这个地址指向本机（127.*、localhost、::1、0.0.0.0，各种写法都认）。界面自己的地址不算。 */
export function isLoopbackUrl(src: string, base: string): boolean {
  let u: URL;
  try { u = new URL(src, base); } catch { return false; }
  if (!/^https?:$/.test(u.protocol) || u.origin === new URL(base).origin) return false;
  const host = u.hostname.toLowerCase().replace(/\.$/, '');   // 2130706433、0x7f.1、127.1 这些写法，URL 已经换成 127.0.0.1
  return /^127(\.\d+){3}$|^0\.0\.0\.0$/.test(host) || host === 'localhost' || host.endsWith('.localhost')
    || ['[::1]', '[::]'].includes(host) || /^\[::ffff:(7f[0-9a-f]{2}:|0:0\])/.test(host);
}

const NAMED: Record<string, string> = { colon: ':', sol: '/', bsol: '\\', period: '.', lsqb: '[', rsqb: ']', tab: '', newline: '' };

/** 一段图的源码（Mermaid）里有没有指向本机的地址。画图库自己会去取图，所以要在交给它之前看。 */
export function mentionsLoopback(code: string, base: string): boolean {
  const char = (n: number) => (n > 0 && n <= 0x10ffff ? String.fromCodePoint(n) : '');
  const text = code
    .replace(/\\(?:x([0-9a-f]{2})|u([0-9a-f]{4})|U([0-9a-f]{8}))/gi, (_, a, b, c) => char(parseInt(a ?? b ?? c, 16)))
    .replace(/&?#(?:x([0-9a-f]+)|(\d+));?/gi, (_, h, d) => char(h ? parseInt(h, 16) : Number(d)))
    .replace(/&([a-z]+);/gi, (m, n: string) => NAMED[n.toLowerCase()] ?? m)
    .replace(/\\\//g, '/');
  return (text.match(/(?:https?:)?[\\/]{2,}[^\s"'`<>(){}|]+|https?:[^\s"'`<>(){}|]+/gi) ?? []).some((u) => isLoopbackUrl(u, base));
}
