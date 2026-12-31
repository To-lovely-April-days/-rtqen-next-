// 照着 nginx.conf.template 把打包好的界面发出去：响应头、转发头、放行哪些地址都从模板里现读，用来在没有 nginx 的机器上
// 核对「正式环境发的那几条响应头，界面受不受得了」。只认模板里用到的那些写法，碰到不认识的就报错；限速不管。
// 它不是 nginx：模板本身的语法对不对，要在服务器上 nginx -t。
//
//   node tests/smoke/serve.mjs <nginx.conf.template> <dist 文件夹> <端口> <后端地址>
import { createReadStream, readFileSync, statSync } from 'node:fs';
import http from 'node:http';
import { extname, join, normalize } from 'node:path';

const [template, dist, port, api] = process.argv.slice(2);
// nginx 1.27 自带类型表里我们用得到的；里面没有 .mjs
const MIME = { html: 'text/html', css: 'text/css', js: 'application/javascript', json: 'application/json', png: 'image/png', svg: 'image/svg+xml', ico: 'image/x-icon',
  jpg: 'image/jpeg', webp: 'image/webp', woff: 'font/woff', woff2: 'font/woff2', txt: 'text/plain', wasm: 'application/wasm' };
const KNOWN = new Set(['listen', 'server_name', 'root', 'index', 'client_max_body_size', 'resolver', 'gzip', 'gzip_comp_level', 'gzip_min_length', 'gzip_proxied', 'gzip_vary',
  'gzip_types', 'location', 'set', 'proxy_pass', 'proxy_http_version', 'proxy_set_header', 'proxy_buffering', 'proxy_cache', 'proxy_request_buffering', 'proxy_read_timeout',
  'proxy_send_timeout', 'proxy_connect_timeout', 'add_header', 'try_files', 'types', 'default_type', 'return', 'limit_req', 'limit_req_zone', 'limit_req_status', 'error_page', 'server']);

function parse(text) {
  const tokens = [];
  for (const m of text.matchAll(/#[^\n]*|"((?:[^"\\]|\\.)*)"|'((?:[^'\\]|\\.)*)'|\$\{\w+\}|[{};]|(?:\$\{\w+\}|[^\s{};"'])+/g)) {
    if (m[0].startsWith('#')) continue;
    tokens.push(m[1] ?? m[2] ?? m[0]);
    if (m[1] !== undefined || m[2] !== undefined) tokens[tokens.length - 1] = { quoted: m[1] ?? m[2] };
  }
  let i = 0;
  const block = () => {
    const out = [];
    let words = [];
    while (i < tokens.length) {
      const t = tokens[i++];
      if (t === '}') return out;
      if (t === ';' || t === '{') {
        const d = { name: words[0], args: words.slice(1) };
        if (!KNOWN.has(d.name)) throw new Error('nginx.conf.template 里有不认识的写法：' + d.name);
        if (t === '{') d.body = block();
        out.push(d); words = [];
      } else words.push(typeof t === 'object' ? t.quoted : t);
    }
    return out;
  };
  return block();
}

const server = parse(readFileSync(template, 'utf8')).find((d) => d.name === 'server').body;
const all = (body, name) => body.filter((d) => d.name === name);
const locations = all(server, 'location').map((d) => ({ mod: d.args.length > 1 ? d.args[0] : '', path: d.args.at(-1), body: d.body }));

/** nginx 选 location 的规矩：= 最先；最长的前缀，带 ^~ 就定了；再按先后试正则；都没有就用最长前缀。 */
function pick(path) {
  const exact = locations.find((l) => l.mod === '=' && l.path === path);
  if (exact) return exact;
  const best = locations.filter((l) => (l.mod === '' || l.mod === '^~') && l.path.startsWith('/') && path.startsWith(l.path)).sort((a, b) => b.path.length - a.path.length)[0];
  if (best?.mod === '^~') return best;
  return locations.find((l) => l.mod === '~' && new RegExp(l.path).test(path)) ?? best;
}
/** 这几样指令：location 里自己写了一条，外层的就全不继承。 */
const inherit = (loc, name) => { const own = all(loc.body, name); return own.length ? own : all(server, name); };
const isFile = (p) => { try { return statSync(p).isFile(); } catch { return false; } };

http.createServer((req, res) => {
  const vars = { host: req.headers.host, remote_addr: req.socket.remoteAddress, scheme: 'http' };
  const val = (s) => s.replaceAll('${API_TARGET}', api).replace(/\$(\w+)/g, (_, k) => vars[k] ?? '');
  for (const d of all(server, 'set')) vars[d.args[0].slice(1)] = val(d.args[1]);
  let path = decodeURIComponent(new URL(req.url, 'http://x').pathname);
  let loc = pick(path);
  const headers = (status) => Object.fromEntries(inherit(loc, 'add_header')
    .filter((d) => d.args[2] === 'always' || [200, 201, 204, 206, 301, 302, 303, 304, 307, 308].includes(status)).map((d) => [d.args[0], val(d.args[1])]).filter(([, v]) => v));
  const end = (status, body = '') => { res.writeHead(status, headers(status)); res.end(body); };

  for (const d of all(loc.body, 'set')) vars[d.args[0].slice(1)] = val(d.args[1]);
  const ret = all(loc.body, 'return')[0];
  if (ret) return end(Number(ret.args[0]), ret.args[1]);
  const pass = all(loc.body, 'proxy_pass')[0];
  if (pass) {
    const h = { ...req.headers };
    for (const d of inherit(loc, 'proxy_set_header')) { const k = d.args[0].toLowerCase(), v = val(d.args[1]); if (v) h[k] = v; else delete h[k]; }
    const to = new URL(val(pass.args[0]));
    const up = http.request({ host: to.hostname, port: to.port, method: req.method, path: req.url, headers: h }, (r) => {
      res.writeHead(r.statusCode, { ...r.headers, ...headers(r.statusCode) });
      r.pipe(res);
    });
    up.on('error', () => (res.headersSent ? res.destroy() : end(502)));
    res.on('close', () => up.destroy());
    req.pipe(up);
    return undefined;
  }
  // 静态文件：try_files 找不到就内部转到最后那一项（转过去以后重新选 location，响应头按新的那条来）
  const file = () => join(dist, normalize(path));
  if (!isFile(file())) {
    const last = all(loc.body, 'try_files')[0]?.args.at(-1);
    if (!last || last.startsWith('=')) return end(404);
    path = last; loc = pick(path);
    if (!isFile(file())) return end(404);
  }
  const own = all(loc.body, 'types').length ? undefined : MIME[extname(path).slice(1)];
  const type = own ?? all(loc.body, 'default_type')[0]?.args[0] ?? 'application/octet-stream';
  res.writeHead(200, { 'Content-Type': type, 'Content-Length': statSync(file()).size, ...headers(200) });
  createReadStream(file()).pipe(res);
  return undefined;
}).listen(Number(port), '127.0.0.1', () => console.log(`照 ${template} 发 ${dist}：http://localhost:${port}`));
