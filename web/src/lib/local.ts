// 助手在这台电脑上干活（本机助手），界面这边要用的：问客户端现在怎么样、该显示什么、能不能发。
// 约定见 docs/本机助手接口.md 第 5.1、7 节。/__rtqen/goose/… 是桌面客户端本机才有的地址，浏览器里没有。
// 这个文件不引别的文件，也不画界面：规则都是普通函数，测试直接调（tests/local-assistant.test.mjs）。

export type LocalPhase = 'unsupported' | 'signed_out' | 'off' | 'need_download' | 'downloading' | 'verifying' | 'starting' | 'linking' | 'ready' | 'failed';

export interface LocalStatus {
  api: number; phase: LocalPhase; enabled: boolean; error: string;
  deviceId: string; deviceName: string; folder: string;
  download: { done: number; total: number } | null;
}
/** 问到的：客户端的状态；'old' = 客户端太旧，没有这个功能；null = 还没问到。 */
export type LocalState = LocalStatus | 'old' | null;

/** 对话在哪台电脑上跑（对话清单、SSE 的 meta 里带）；null = 在服务器上。 */
export interface SessionLocal { deviceId: string; deviceName: string; folder: string }

/** 确认卡上的那件事（ask 事件里的 action）。 */
export interface LocalAction {
  askId: string; kind: 'shell' | 'write' | 'edit' | 'other'; deviceName: string; folder: string;
  command: string | null; path: string | null; content: string | null; before: string | null; after: string | null;
  outside: boolean | null; truncated: boolean; waiting: number;
}
export type LocalOption = 'allow_once' | 'reject_once';

export const ALLOW_LABEL = '允许这一次';
export const REJECT_LABEL = '这次不允许';
export const LINK_LOST = 'LOCAL_LINK_LOST';
export const TOO_OLD = '更新 RTQEN 以后，助手才能在这台电脑上干活';

const PHASES: readonly string[] = ['unsupported', 'signed_out', 'off', 'need_download', 'downloading', 'verifying', 'starting', 'linking', 'ready', 'failed'];
const BASE = '/__rtqen/goose/';

/** 客户端回的东西 → 状态。404、不是对象、没有 api、api 比 1 小：客户端太旧。 */
export function readStatus(httpStatus: number, body: unknown): LocalState {
  if (httpStatus === 404) return 'old';
  const b = (body && typeof body === 'object' ? body : {}) as Record<string, unknown>;
  if (typeof b.api !== 'number' || b.api < 1) return 'old';
  const str = (v: unknown) => (typeof v === 'string' ? v : '');
  const d = b.download as { done?: unknown; total?: unknown } | null | undefined;
  const known = PHASES.includes(str(b.phase));
  return {
    api: b.api, enabled: b.enabled === true, error: known ? str(b.error) : TOO_OLD,
    phase: known ? (b.phase as LocalPhase) : 'failed',
    deviceId: str(b.deviceId), deviceName: str(b.deviceName), folder: str(b.folder),
    download: d && typeof d === 'object' ? { done: Number(d.done) || 0, total: Number(d.total) || 0 } : null,
  };
}

export async function localStatus(): Promise<LocalState> {
  const r = await fetch(BASE + 'status', { cache: 'no-store' });
  if (!r.ok && r.status !== 404) throw new Error('客户端没有回应');
  return readStatus(r.status, await r.json().catch(() => null));
}

export type LocalCmd = 'enable' | 'disable' | 'download' | 'download/cancel' | 'folder';

/** 叫客户端做一件事。不带任何参数：文件夹只能由人在系统窗口里挑。 */
export async function localDo(cmd: LocalCmd): Promise<LocalState> {
  const r = await fetch(BASE + cmd, { method: 'POST' });
  const body: unknown = await r.json().catch(() => null);
  if (!r.ok && r.status !== 404) {
    const m = (body as { message?: unknown; error?: unknown } | null) ?? {};
    throw new Error([m.message, m.error].find((x): x is string => typeof x === 'string' && !!x) ?? '客户端没有做成，再试一次');
  }
  return readStatus(r.status, body);
}

/** 多久问一次：正在变的时候每秒，其余 5 秒；太旧的客户端不用再问。 */
export function pollMs(s: LocalState): number | false {
  if (s === 'old') return false;
  return s && ['downloading', 'verifying', 'starting', 'linking'].includes(s.phase) ? 1000 : 5000;
}

/** 路径的最后一段（Windows、macOS 的写法都认）；盘的根目录原样。 */
export function folderName(path: string): string {
  return path.split(/[\\/]/).filter(Boolean).pop() ?? path;
}

/** 看不见的、会改变显示顺序的字符换成看得见的写法，防止命令看着是一样、跑的是另一样。换行（含 Windows 的 \r\n）、制表符照旧。
 * 按字符的类别认，不列编号：控制符、格式符、本来就不显示的，加上不是普通空格的空格和盲文空白。中文的全角空格（U+3000）
 * 宽一倍、看得出来，正文里又常用，照旧。 */
const HIDDEN = /(?![\n\t])[\p{Cc}\p{Cf}\p{Default_Ignorable_Code_Point}\p{Zl}\p{Zp}\u2800]|(?![ \u3000])\p{Zs}/gu;
export function visible(text: string): string {
  return text.replace(/\r\n/g, '\n')
    .replace(HIDDEN, (c) => `⟨U+${c.codePointAt(0)!.toString(16).toUpperCase().padStart(4, '0')}⟩`);
}

export const lineCount = (shown: string) => shown.split('\n').length;

const mb = (n: number) => Math.max(1, Math.round(n / 1048576));

/** 输入框上面那一条。act 是按钮做的事；tone 只管图标颜色。 */
export interface LocalBar {
  icon: string; tone: 'info' | 'warn' | 'mute'; title: string; detail?: string;
  act?: { label: string; cmd: LocalCmd };
  /** 下载进度 0–1 */
  progress?: number;
  /** 正在等：前面转圈 */
  wait?: boolean;
}
export interface LocalView {
  /** 输入框里的小标签；null 不出。fixed = 开过的对话，不能换地方 */
  chip: { text: string; title: string; fixed: boolean } | null;
  bar: LocalBar | null;
  /** 现在不能发 */
  blocked: boolean;
  /** 对话在别的电脑上（或者这里是浏览器）：只能看 */
  away: boolean;
  /** 新对话发送时带上的电脑编号；null 就是在服务器上跑 */
  sendId: string | null;
  /** 「＋」菜单里的开关；null 不出 */
  menu: { on: boolean; note: string; disabled: boolean } | null;
}

function phaseBar(s: LocalStatus): LocalBar | null {
  switch (s.phase) {
    case 'need_download':
      return { icon: 'download', tone: 'info', title: `第一次用要下载约 ${s.download?.total ? mb(s.download.total) : 65} MB`,
        detail: s.error || '从公司服务器下载，下好会自动核对', act: { label: '下载', cmd: 'download' } };
    case 'downloading': {
      const { done, total } = s.download ?? { done: 0, total: 0 };
      return { icon: 'download', tone: 'info', title: total ? `正在下载 ${Math.floor(done / 1048576)} / ${mb(total)} MB` : '正在下载…',
        progress: total ? Math.min(1, done / total) : 0, act: { label: '取消', cmd: 'download/cancel' } };
    }
    case 'verifying': return { icon: 'shield', tone: 'info', title: '正在核对…', wait: true };
    case 'signed_out': case 'starting': case 'linking': return { icon: 'plug', tone: 'info', title: '正在连接…', wait: true };
    case 'failed': return { icon: 'warn', tone: 'warn', title: s.error || '这台电脑上的助手没有起来',
      // 版本对不上的，重试没有用，要更新 RTQEN
      act: s.error === TOO_OLD ? undefined : { label: '重试', cmd: 'enable' } };
    default: return null;
  }
}

/** 照着接口文档第 7 节的表：现在该显示什么、能不能发。
 *  asking = 页面刚打开，还没弄清是不是在客户端里、助手开没开：这一小会儿新对话先不发，免得悄悄在服务器上跑。
 *  started = 对话已经开了；sess = 它在哪台电脑上（null 在服务器上）；skip = 小标签点 × 去掉了（只管这条新对话）。 */
export function localView({ inClient, state, started, sess, skip, asking = false }: {
  inClient: boolean; state: LocalState; started: boolean; sess: SessionLocal | null; skip: boolean; asking?: boolean;
}): LocalView {
  const view: LocalView = { chip: null, bar: null, blocked: false, away: false, sendId: null, menu: null };
  if (started && !sess) {
    if (inClient && state && state !== 'old' && state.phase !== 'unsupported')
      view.menu = { on: false, note: '这条对话在服务器上跑，新对话里才能换', disabled: true };
    return view;
  }

  if (sess) {
    view.blocked = true;
    view.chip = { text: sess.folder ? `${folderName(sess.folder)}` : '', title: `在「${sess.deviceName}」上跑${sess.folder ? `，工作文件夹 ${sess.folder}` : ''}`, fixed: true };
    const elsewhere: LocalBar = { icon: 'info', tone: 'mute', title: `这条对话在「${sess.deviceName}」上，请在那台电脑的 RTQEN 里接着问` };
    if (!inClient) { view.chip = null; view.away = true; view.bar = elsewhere; return view; }
    if (state === null) { view.bar = { icon: 'plug', tone: 'info', title: '正在等这台电脑连上', wait: true }; return view; }
    if (state === 'old') { view.bar = { icon: 'info', tone: 'warn', title: TOO_OLD }; return view; }
    if (state.deviceId !== sess.deviceId) { view.chip = null; view.away = true; view.bar = elsewhere; return view; }
    if (state.phase === 'ready') { view.blocked = false; return view; }
    if (state.phase === 'off') view.bar = { icon: 'plug', tone: 'info', title: '正在等这台电脑连上', detail: '「在这台电脑上跑」现在关着，打开才能接着问', act: { label: '打开', cmd: 'enable' } };
    else if (state.phase === 'unsupported') view.bar = { icon: 'info', tone: 'warn', title: '这台电脑现在用不了本机助手，这条对话只能看' };
    else {
      view.bar = phaseBar(state);
      if (view.bar?.title === '正在连接…') view.bar.title = '正在等这台电脑连上';
    }
    return view;
  }

  // 新对话
  if (asking && !skip) { view.blocked = true; return view; }
  if (!inClient || state === null) return view;
  if (state === 'old') { view.menu = { on: false, note: TOO_OLD, disabled: true }; return view; }
  if (state.phase === 'unsupported') return view;
  const on = state.enabled && state.phase !== 'off' && !skip;
  view.menu = { on, note: on ? '开着 · 每次动手都先问你' : '助手能读写文件、跑命令', disabled: state.phase === 'signed_out' };
  if (!on) {
    // 出了事停用的（enabled 也没了）：那句话要让人看到，但不拦着在服务器上问
    if (!skip && state.phase === 'failed') view.bar = phaseBar(state);
    return view;
  }
  view.sendId = state.deviceId;
  view.chip = { text: state.folder ? folderName(state.folder) : '选一个工作文件夹',
    title: state.folder ? `工作文件夹 ${state.folder}；点一下换（只影响新对话）` : '选一个工作文件夹', fixed: false };
  view.bar = phaseBar(state);
  if (state.phase === 'ready' && !state.folder)
    view.bar = { icon: 'folder', tone: 'info', title: '选一个工作文件夹', detail: '助手默认在这个文件夹里干活', act: { label: '选文件夹', cmd: 'folder' } };
  view.blocked = state.phase !== 'ready' || !state.folder;
  return view;
}
