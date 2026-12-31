// 走查用的整套本机环境：假模型 + 真后端（临时 SQLite、真 goose、内存里的假知识库）+ 界面开发服务。
//
//   cd web && node tests/smoke/stack.mjs node tests/smoke/smoke.mjs     起好以后跑后面那条命令，跑完全部关掉
//   cd web && node tests/smoke/stack.mjs                                起好以后一直开着，Ctrl+C 关掉
//
// 可改的环境变量：STACK_DIR 数据放哪（默认系统临时目录里新建一个，跑完删掉）、STACK_PORT 起始端口（默认 8390）、
// STACK_MODE goose 的模式（默认 auto；approve = 每个工具都先问用户）、STACK_HQ=true 当总部那一套起（审定案例要）、
// STACK_DIST=true 不用开发服务，发打包好的 dist，响应头照 nginx.conf.template 来（先 pnpm build；核对内容安全策略用）。
import { spawn } from 'node:child_process';
import { mkdirSync, mkdtempSync, openSync, rmSync, readFileSync } from 'node:fs';
import { homedir, tmpdir } from 'node:os';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

const here = dirname(fileURLToPath(import.meta.url));
const root = resolve(here, '../../..');
const keep = !!process.env.STACK_DIR;
const dir = process.env.STACK_DIR ?? mkdtempSync(join(tmpdir(), 'rtqen-smoke-'));
mkdirSync(dir, { recursive: true });
const port = Number(process.env.STACK_PORT ?? 8390);
const mode = process.env.STACK_MODE ?? 'auto';
const api = `http://127.0.0.1:${port}`;
const web = `http://localhost:${port + 1}`;
const model = `http://127.0.0.1:${port + 2}`;
const PATH = [join(homedir(), '.local/bin'), join(homedir(), '.local/node/bin'), process.env.PATH].join(':');

const kids = [];
function start(name, cmd, args, opts) {
  const log = openSync(join(dir, name + '.log'), 'w');
  // detached：自成一组，关的时候连它起的 goose 一起关
  const p = spawn(cmd, args, { ...opts, detached: true, stdio: ['ignore', log, log] });
  p.on('exit', (code) => { p.gone = true; if (!closing) { console.error(`${name} 自己退了（${code}），看 ${join(dir, name + '.log')}`); try { console.error(readFileSync(join(dir, name + '.log'), 'utf8').slice(-1500)); } catch { /* 没日志 */ } stop(1); } });
  kids.push({ name, p });
}

let closing = false;
async function stop(code) {
  if (closing) return;
  closing = true;
  for (const { p } of kids) if (!p.gone) try { process.kill(-p.pid, 'SIGTERM'); } catch { /* 已经没了 */ }
  for (let i = 0; i < 50 && kids.some((k) => !k.p.gone); i++) await new Promise((r) => setTimeout(r, 100));
  for (const { p } of kids) try { process.kill(-p.pid, 'SIGKILL'); } catch { /* 已经没了 */ }
  if (!keep) rmSync(dir, { recursive: true, force: true });
  process.exit(code);
}
// 带命令跑的时候最多跑这么多分钟，免得卡住了没人关
if (process.argv.length > 2) setTimeout(() => { console.error('超时，全部关掉'); void stop(1); }, Number(process.env.STACK_MINUTES ?? 9) * 60_000).unref();
process.on('SIGINT', () => stop(130));
process.on('SIGTERM', () => stop(143));

async function ready(url, name) {
  for (let i = 0; i < 120; i++) {
    try { if ((await fetch(url)).status < 500) return; } catch { /* 还没起来 */ }
    await new Promise((r) => setTimeout(r, 500));
  }
  console.error(name + ' 一分钟还没起来，看 ' + dir);
  await stop(1);
}

start('model', 'python3', [join(here, 'fake_model.py'), String(port + 2)], { cwd: dir, env: { ...process.env, PATH } });
start('server', join(root, 'server/.venv/bin/uvicorn'), ['app.main:create_app', '--factory', '--app-dir', join(root, 'server'), '--port', String(port)], {
  cwd: dir,
  env: {
    ...process.env, PATH,
    JWT_ALLOW_INSECURE_DEV_KEY: 'true',   // 用的是默认管理员口令：不开这个，后端不肯起
    JWT_SIGNING_KEY: 'smoke-only-signing-key-0123456789abcdef',
    DATABASE_URL: `sqlite+pysqlite:///${join(dir, 'smoke.db')}`,
    FILES_ROOT: join(dir, 'files'),
    SEED_CONFIG: JSON.stringify({ 'app.drive_only': 'off', 'ppt.template_dir': join(root, 'deploy/ppt-templates') }),   // 镜像里是 /app/ppt-templates
    GOOSE_ROOT: join(dir, 'goose'),
    GOOSE_BIN: process.env.GOOSE_BIN ?? join(root, 'spike/goose/node_modules/.bin/goose'),
    GOOSE_MODE: mode,
    GOOSE_DEVELOPER_TOOLS: 'shell,write',   // 本机临时文件夹里跑，只用来出「让不让用」的卡
    GOOSE_MODEL: 'fake-model', OPENAI_HOST: model, OPENAI_API_KEY: 'smoke',
    STEWARD_MCP_URL: `${api}/mcp`,
    KB_SYNC_SECONDS: '2',
    NODE_IS_HEADQUARTERS: process.env.STACK_HQ ?? 'false',
  },
});
const dist = process.env.STACK_DIST === 'true';
start('web', dist ? process.execPath : join(root, 'web/node_modules/.bin/vite'),
  dist ? [join(here, 'serve.mjs'), join(root, 'web/nginx.conf.template'), join(root, 'web/dist'), String(port + 1), api] : ['--port', String(port + 1), '--strictPort'], {
  cwd: join(root, 'web'), env: { ...process.env, PATH, API_TARGET: api },
});
await ready(api + '/api/auth/me', '后端');
await ready(web, '界面');
await ready(model + '/v1/models', '假模型');
console.log(`起好了：界面 ${web}，后端 ${api}，goose 模式 ${mode}，数据和日志在 ${dir}`);

const [cmd, ...args] = process.argv.slice(2);
if (cmd) {
  const p = spawn(cmd, args, { stdio: 'inherit', env: { ...process.env, PATH, SMOKE_BASE: web, SMOKE_API: api } });
  p.on('exit', (code) => stop(code ?? 1));
} else {
  await new Promise(() => { setInterval(() => {}, 1 << 30); });
}
