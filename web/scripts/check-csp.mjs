// 打包完核对：页面里直接写着的脚本，它的 sha256 要在 nginx.conf.template 的内容安全策略里。
// 对不上的话浏览器不执行那段脚本——index.html 那段不执行，加载画面就一直盖在界面上。
import { createHash } from 'node:crypto';
import { existsSync, readFileSync, readdirSync } from 'node:fs';
import { fileURLToPath } from 'node:url';

const root = fileURLToPath(new URL('..', import.meta.url));
const conf = readFileSync(root + 'nginx.conf.template', 'utf8');
const csp = /set \$csp "([^"]+)"/.exec(conf)?.[1] ?? '';
const scriptSrc = csp.split(';').map((d) => d.trim()).find((d) => d.startsWith('script-src ')) ?? '';

/** 一个页面里直接写着的脚本各自的 sha256（浏览器先把换行统一成 \n 再算）。 */
export const inlineHashes = (html) => [...html.replace(/\r\n?/g, '\n').matchAll(/<script(?![^>]*\bsrc=)[^>]*>([\s\S]*?)<\/script>/g)]
  .map((m) => `'sha256-${createHash('sha256').update(m[1]).digest('base64')}'`);

export function check(dir) {
  const bad = [];
  const want = new Set();
  // preview-frame.html 有自己的一条策略，不在这里核
  for (const f of readdirSync(root + dir).filter((x) => x.endsWith('.html') && x !== 'preview-frame.html')) {
    for (const h of inlineHashes(readFileSync(`${root}${dir}/${f}`, 'utf8'))) {
      want.add(h);
      if (!scriptSrc.includes(h)) bad.push(`${f} 里直接写的脚本变了，nginx.conf.template 的 script-src 要加上 ${h}`);
    }
  }
  for (const h of scriptSrc.match(/'sha256-[^']+'/g) ?? []) if (!want.has(h)) bad.push(`nginx.conf.template 里的 ${h} 已经没有页面在用，去掉`);
  return bad;
}

if (process.argv[1] === fileURLToPath(import.meta.url)) {
  if (!existsSync(root + 'dist')) { console.error('还没有 dist，先打包'); process.exit(1); }
  const bad = check('dist');
  if (bad.length) { console.error('内容安全策略和页面对不上：\n  ' + bad.join('\n  ')); process.exit(1); }
  console.log('内容安全策略和页面里的脚本对得上。');
}
