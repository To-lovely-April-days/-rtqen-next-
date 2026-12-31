// E15 模型与运行参数 + E16 备份与远程接入。
// 界面必须自己扛的需求：和知识库对不上的文件有几份常驻页底、把「没备份什么」写在界面上（灰卡）。
// 向量、重排、切分、解析归知识库（RAGFlow）管，在它自己的后台里设，这里没有这些项。
import React, { useState } from 'react';
import OpenSwitches from './OpenSwitches';
import ToolsTab from './ToolsTab';
import { LevelsCard } from './LevelsCard';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { get, post, put, ApiError } from '../../lib/api';
import { ErrorBox, InfoBox, Spinner } from '../../components/Common';
import { useClientVersion } from '../../lib/rtqen';
import { formatDateTime } from '../../lib/time';

interface BackupStatus {
  rows: { kind: string; configured: boolean; last: null | {
    startedAt: string; finishedAt: string | null; ok: boolean | null; sizeBytes: number | null;
    target: string | null; error: string | null; acknowledgedBy: string | null; acknowledgedAt: string | null;
  } }[];
  note: string;
}
/** 和知识库对账的那一行：接口沿用老名字，数的是文件。 */
interface KbConsistency { currentModel: string; totalChunks: number; inconsistent: number; }

const KIND_LABEL: Record<string, string> = {
  LocalIncremental: '本地增量', LocalFull: '本地全量', RemoteFull: '异地全量',
};

/** 可编辑的运行参数分组（键名即 sys_config 键，改后即时生效——10.4 无硬编码）。 */
const GROUPS: { title: string; keys: [string, string][] }[] = [
  {
    // 助手在对话里搜资料不看这两项（那边的条数和提醒是知识库工具自己的），所以名字里写明用在哪
    title: '检索与问答',
    keys: [
      ['retrieval.rerank_top_n', '「为你推荐」每个方向找几段'],
      ['retrieval.score_threshold', '「没找到」的分数线（0 到 1）'],
    ],
  },
  {
    // 管的是助手的看图、识别文字、内置浏览器的看画面。知识库解析文档时看不看图由 RAGFlow 定，不归这里。
    // 要求对话模型能看图：vLLM 启动时去掉 --language-model-only
    title: '图片理解',
    keys: [
      ['vision.enabled', '助手能看图（true/false，默认 false）'],
      ['vision.url', '看图接口地址（留空=同对话模型）'],
      ['vision.name', '看图模型名（留空=同对话模型）'],
    ],
  },
  {
    // 助手的「画图、改图」工具：形象、海报这类要好看的图交给服务器上的图像服务（deploy/imagegen）。
    // 留空 = 没装：助手不给这个工具，遇到这类要求如实说做不了
    title: '画图、改图',
    keys: [
      ['assistant.image_gen_url', '图像服务地址（如 http://host.docker.internal:8003；留空=没装）'],
    ],
  },
  {
    title: '上传与会话',
    keys: [
      ['upload.max_file_mb', '单文件上限 MB'], ['auth.jwt_lifetime_minutes', '登录有效期（分钟）'],
      ['translate.batch_chars', '翻译单批字数'],
    ],
  },
  {
    // 同事都在内网，按 IP 查不出在哪；填公司所在城市，服务器每 30 分钟去高德取一次（lbs.amap.com 注册，Key 选「Web 服务」）
    title: '首页天气',
    keys: [['home.weather_city', '公司所在城市（如 上海；留空不显示天气）'], ['home.weather_api_key', '高德 Key（Web 服务类型）']],
  },
];

/** 系统设置左边的分区目录（设计稿 AdminSettings2）：前几项在同一页上，点了跳过去；助手工具、备份单独一页。 */
const SECTIONS: [string, string][] = [
  ['st-open', '开放给员工'], ['st-model', '模型与思考档位'],
  ['st-检索与问答', '检索与问答'], ['tools', '助手工具'], ['backup', '备份与远程接入'],
];

export default function SettingsPage() {
  const [tab, setTab] = useState<'params' | 'tools' | 'backup'>('params');
  const [cur, setCur] = useState('st-open');
  const go = (id: string) => {
    setCur(id);
    if (id === 'tools' || id === 'backup') { setTab(id); return; }
    setTab('params');
    // 切回参数页后等它画出来再跳
    setTimeout(() => document.getElementById(id)?.scrollIntoView({ behavior: 'smooth', block: 'start' }), 0);
  };
  return (
    <div className="st">
      <nav className="st-nav" aria-label="设置分区">
        {SECTIONS.map(([id, label]) => (
          <button key={id} type="button" className={'st-nv' + (cur === id ? ' on' : '')} onClick={() => go(id)}>{label}</button>
        ))}
        <p>改完立刻生效；会影响所有人的，改之前想清楚为什么。</p>
      </nav>
      <div className="st-body">
        {tab === 'params' ? <ParamsTab /> : tab === 'tools' ? <ToolsTab /> : <BackupTab />}
      </div>
    </div>
  );
}

// ─── E15 · 对话模型选择 ─────────────────────────────────
// 按部署设置 / DeepSeek 在线（OpenAI 兼容 + 密钥）/ 本地模型（OpenAI 兼容端点）。
// 名称与地址都是配置值（界面文案约束的例外面）；图标走外链，加载失败降级为字母块。
interface ModelOption {
  id: string; title: string; badge: string; iconUrl: string | null;
  iconFallback: string; fallbackBg: string; fallbackFg: string;
  desc: string; url: string | null; modelName: string | null; needsKey: boolean; urlEditable: boolean;
}
const MODEL_OPTIONS: ModelOption[] = [
  {
    // 后端存的还是 stub（老系统叫「内置演示应答」，现在没有这种回答）：选它等于没在这里选过
    id: 'stub', title: '按部署设置', badge: '不在这里选',
    iconUrl: null, iconFallback: '默', fallbackBg: '#eef1f5', fallbackFg: '#5a6673',
    desc: '用服务器部署文件里写的那个模型和地址，这里不另外指定。',
    url: null, modelName: null, needsKey: false, urlEditable: false,
  },
  {
    id: 'deepseek', title: 'DeepSeek', badge: '在线服务',
    // 官方站点图标外链；离线或内网白名单环境加载不到时降级为品牌色块
    iconUrl: 'https://www.deepseek.com/favicon.ico', iconFallback: 'D', fallbackBg: '#4D6BFE', fallbackFg: '#ffffff',
    desc: '官方在线接口，需要接口密钥。对话数据会发往外部服务——机密内容是否允许出网，请先按公司规定确认。',
    url: 'https://api.deepseek.com/v1', modelName: 'deepseek-chat', needsKey: true, urlEditable: false,
  },
  {
    id: 'qwen-local', title: 'Qwen/Qwen3.8-27B', badge: '本地部署',
    iconUrl: 'https://qwenlm.github.io/favicon.ico', iconFallback: 'Q', fallbackBg: '#6A48F6', fallbackFg: '#ffffff',
    desc: '本机或内网推理服务上的本地模型，数据不出内网。服务地址可按实际部署修改。',
    url: 'http://127.0.0.1:8000/v1', modelName: 'Qwen/Qwen3.8-27B', needsKey: false, urlEditable: true,
  },
  {
    // 2026-12-30 用户定换成它。模型服务要先在服务器上切过去（deploy/model-switch/glimmer.sh），再在这里选
    id: 'glimmer-local', title: 'Muse Glimmer 1.5 30B', badge: '本地部署',
    iconUrl: null, iconFallback: 'M', fallbackBg: '#0866FF', fallbackFg: '#ffffff',
    desc: 'Meta 的本地模型，面向连续干活和调工具，自带看图。数据不出内网。要先在服务器上把模型服务切到它，再在这里选。',
    url: 'http://127.0.0.1:8000/v1', modelName: 'meta-models/Muse-Glimmer-1.5-30B-NVFP4', needsKey: false, urlEditable: true,
  },
];

function ModelIcon({ opt }: { opt: ModelOption }) {
  const [failed, setFailed] = useState(false);
  if (!opt.iconUrl || failed) {
    return (
      <div style={{ width: 30, height: 30, borderRadius: 7, background: opt.fallbackBg, color: opt.fallbackFg, display: 'flex', alignItems: 'center', justifyContent: 'center', fontSize: 14, fontWeight: 700, flexShrink: 0 }}>
        {opt.iconFallback}
      </div>
    );
  }
  return <img src={opt.iconUrl} alt="" width={30} height={30} style={{ borderRadius: 7, flexShrink: 0 }} onError={() => setFailed(true)} />;
}

/** 对话模型选择卡（E15），运行时切换。密钥只在输入了新值时提交（读取端回显掩码，原样存回会覆盖真密钥）。 */
const KEYS = { provider: 'model.chat.provider', url: 'model.chat.url', name: 'model.chat.name', apiKey: 'model.chat.api_key' };
function ChatModelPicker({ cfg }: { cfg: Record<string, string> }) {
  const options = MODEL_OPTIONS;
  const qc = useQueryClient();
  const current = cfg[KEYS.provider] ?? 'stub';
  const editableOpt = options.find((o) => o.urlEditable);
  // 现在用的是哪个「地址可改」的选项都算（本地模型有两个：Qwen 和 Muse Glimmer），不然选了第二个以后地址框会变回出厂的 127.0.0.1
  const currentEditable = !!options.find((o) => o.id === current)?.urlEditable;
  const [selected, setSelected] = useState(current);
  const [apiKey, setApiKey] = useState('');
  const [localUrl, setLocalUrl] = useState(
    cfg[KEYS.url] && currentEditable ? cfg[KEYS.url] : (editableOpt?.url ?? ''));
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [applied, setApplied] = useState(false);

  const opt = options.find((o) => o.id === selected) ?? options[0];
  const keyMasked = cfg[KEYS.apiKey] ?? '';
  const keyReady = !opt.needsKey || apiKey.trim().length > 0 || keyMasked.length > 0;
  const dirty = selected !== current || apiKey.trim().length > 0
    || (opt.urlEditable && localUrl.trim() !== (cfg[KEYS.url] ?? ''));

  const apply = async () => {
    setBusy(true);
    setError(null);
    setApplied(false);
    try {
      const values: Record<string, string> = { [KEYS.provider]: selected };
      if (opt.url) values[KEYS.url] = opt.urlEditable ? localUrl.trim() : opt.url;
      if (opt.modelName) values[KEYS.name] = opt.modelName;
      if (opt.needsKey && apiKey.trim()) values[KEYS.apiKey] = apiKey.trim();
      await put('/api/config', { values });
      setApiKey('');
      setApplied(true);
      void qc.invalidateQueries({ queryKey: ['config'] });
    } catch (err) {
      setError(err instanceof ApiError ? err.message : '保存失败');
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="card" style={{ padding: '14px 16px', marginBottom: 16 }}>
      <div style={{ fontSize: 12.5, fontWeight: 600, marginBottom: 4 }}>对话模型</div>
      <div className="hint" style={{ marginBottom: 12, lineHeight: 1.65 }}>助手、翻译都用它，改后即时生效、不用重启。</div>
      <div style={{ display: 'flex', gap: 10, flexWrap: 'wrap', marginBottom: 12 }}>
        {options.map((o) => {
          const on = selected === o.id;
          const isCurrent = current === o.id;
          return (
            <div key={o.id} onClick={() => setSelected(o.id)}
              style={{
                width: 226, padding: '12px 13px', borderRadius: 7, cursor: 'pointer',
                border: `1.5px solid ${on ? 'var(--accent)' : 'var(--line)'}`,
                background: on ? 'var(--accent-bg)' : 'var(--panel)',
              }}>
              <div style={{ display: 'flex', alignItems: 'center', gap: 9, marginBottom: 7 }}>
                <ModelIcon opt={o} />
                <div style={{ minWidth: 0 }}>
                  <div style={{ fontSize: 12.5, fontWeight: 600, whiteSpace: 'nowrap', overflow: 'hidden', textOverflow: 'ellipsis' }}>{o.title}</div>
                  <div style={{ display: 'flex', gap: 5, marginTop: 2 }}>
                    <span className="pill pill-neutral">{o.badge}</span>
                    {isCurrent && <span className="pill" style={{ background: '#e6f2ec', color: '#1c6b45', border: '1px solid #c2ded1' }}>当前生效</span>}
                  </div>
                </div>
              </div>
              <div style={{ fontSize: 11, lineHeight: 1.6, color: 'var(--ink-2)' }}>{o.desc}</div>
            </div>
          );
        })}
      </div>

      {opt.needsKey && (
        <div style={{ display: 'flex', alignItems: 'center', gap: 8, marginBottom: 10 }}>
          <span style={{ fontSize: 11.5, color: 'var(--ink-2)', width: 64 }}>接口密钥</span>
          <input className="m" type="password" value={apiKey} onChange={(e) => setApiKey(e.target.value)}
            placeholder={keyMasked ? `已配置（${keyMasked}），要更换才输入` : '必填'}
            style={{ height: 28, width: 300, padding: '0 9px', border: '1px solid var(--line-strong)', borderRadius: 4, fontSize: 12.5 }} />
          <span className="hint">读取端只回显掩码，明文不回传浏览器</span>
        </div>
      )}
      {opt.urlEditable && (
        <div style={{ display: 'flex', alignItems: 'center', gap: 8, marginBottom: 10 }}>
          <span style={{ fontSize: 11.5, color: 'var(--ink-2)', width: 64 }}>服务地址</span>
          <input className="m" value={localUrl} onChange={(e) => setLocalUrl(e.target.value)}
            style={{ height: 28, width: 300, padding: '0 9px', border: '1px solid var(--line-strong)', borderRadius: 4, fontSize: 12.5 }} />
          <span className="hint">本地服务的兼容端点</span>
        </div>
      )}
      {opt.needsKey && !keyReady && <div className="hint" style={{ color: 'var(--cls-int-fg)', marginBottom: 10 }}>未配置接口密钥前无法应用该选项。</div>}

      {error && <div style={{ marginBottom: 10 }}><ErrorBox message={error} /></div>}
      {applied && <div style={{ marginBottom: 10 }}><InfoBox>已应用，约 5 秒内对新请求生效。模型异常时问答会如实报错，不会退回旧应答。</InfoBox></div>}
      <button className="pbtn" style={{ height: 28, padding: '0 14px' }} disabled={busy || !dirty || !keyReady} onClick={() => void apply()}>
        应用模型选择
      </button>
    </div>
  );
}

// ─── E15 ────────────────────────────────────────────────
function ParamsTab() {
  const qc = useQueryClient();
  const cfg = useQuery({ queryKey: ['config'], queryFn: () => get<Record<string, string>>('/api/config') });
  const sentinel = useQuery({ queryKey: ['embed-consistency'], queryFn: () => get<KbConsistency>('/api/ops/embedding-consistency') });
  const [draft, setDraft] = useState<Record<string, string>>({});
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [saved, setSaved] = useState(false);
  const [rebuilding, setRebuilding] = useState(false);
  const [rebuildMsg, setRebuildMsg] = useState<string | null>(null);

  const rebuild = async () => {
    setRebuilding(true);
    setRebuildMsg(null);
    try {
      const r = await post<{ documents: number; switched?: number; failed?: number }>('/api/ops/embedding-rebuild', {});
      setRebuildMsg([`重新送了 ${r.documents} 份`, r.switched ? `对上开关 ${r.switched} 份` : '', r.failed ? `没成 ${r.failed} 份` : ''].filter(Boolean).join('，')
        + '。知识库重新读完之前，这几份可能查不到；这里的数字会跟着降下来。');
      void qc.invalidateQueries({ queryKey: ['embed-consistency'] });
    } catch (err) {
      setRebuildMsg(err instanceof ApiError ? err.message : '没有送成，请稍后重试');
    } finally {
      setRebuilding(false);
    }
  };

  const values = { ...(cfg.data ?? {}), ...draft };
  const dirty = Object.keys(draft).filter((k) => draft[k] !== (cfg.data ?? {})[k]);

  const save = async () => {
    setBusy(true);
    setError(null);
    setSaved(false);
    try {
      const changes = Object.fromEntries(dirty.map((k) => [k, draft[k]]));
      await put('/api/config', { values: changes });
      setDraft({});
      setSaved(true);
      void qc.invalidateQueries({ queryKey: ['config'] });
    } catch (err) {
      setError(err instanceof ApiError ? err.message : '保存失败');
    } finally {
      setBusy(false);
    }
  };

  if (cfg.isLoading) return <div style={{ padding: 30 }}><Spinner text="载入配置…" /></div>;
  const fi: React.CSSProperties = { height: 28, width: 130, padding: '0 9px', border: '1px solid var(--line-strong)', borderRadius: 4, fontSize: 12.5, fontFamily: 'var(--font)' };

  return (
    <div className="sc" style={{ flexGrow: 1, minHeight: 0, padding: '24px 40px 40px' }}>
      <div className="admin-wrap">
        <section id="st-open" className="st-sec"><h2>开放给员工</h2><OpenSwitches /></section>

        <section id="st-model" className="st-sec"><h2>模型与思考档位</h2>
        <ChatModelPicker cfg={cfg.data ?? {}} />

        <LevelsCard values={values} onChange={(k, val) => setDraft((d) => ({ ...d, [k]: val }))} />
        </section>

        {GROUPS.map((g) => (
          <div key={g.title} id={`st-${g.title}`} className="card st-sec" style={{ padding: '14px 16px', marginBottom: 12 }}>
            <div style={{ fontSize: 12.5, fontWeight: 600, marginBottom: 10 }}>{g.title}</div>
            {g.keys.map(([key, label]) => (
              <div key={key} style={{ display: 'flex', alignItems: 'center', gap: 12, padding: '6px 0', borderBottom: '1px solid var(--line-soft)' }}>
                <span style={{ overflowWrap: 'anywhere', fontSize: 12.5, width: 170 }}>{label}</span>
                <span className="m hint" style={{ width: 220 }}>{key}</span>
                <input className="m" style={{ ...fi, width: key.endsWith('url') ? 280 : 130 }} value={values[key] ?? ''}
                  onChange={(e) => setDraft((d) => ({ ...d, [key]: e.target.value }))} />
              </div>
            ))}
          </div>
        ))}

        {/* 分数线管什么、不管什么 */}
        <div style={{ padding: '12px 14px', borderRadius: 6, background: 'var(--bg-soft)', border: '1px solid var(--line-soft)', marginBottom: 12 }}>
          <div style={{ fontSize: 12, lineHeight: 1.7, color: 'var(--ink-2)' }}>
            「没找到」的分数线用在「回答质量」和「自我改进」里：判断同事反馈的那条回答是不是资料没搜到。助手在对话里搜资料不按它挡内容，改它不会改变回答。
          </div>
        </div>

        {error && <div style={{ marginBottom: 10 }}><ErrorBox message={error} /></div>}
        {saved && <div style={{ marginBottom: 10 }}><InfoBox>已保存，改后即时生效（约 5 秒内）。变更已入操作留痕。</InfoBox></div>}
        <button className="pbtn" style={{ height: 30, padding: '0 16px' }} disabled={busy || dirty.length === 0} onClick={() => void save()}>
          保存 {dirty.length > 0 ? `${dirty.length} 项变更` : ''}
        </button>

        {/* 对账行：常驻页底，不能只写日志；重新送的按钮就近放在数字旁边 */}
        <div className="m" style={{ marginTop: 20, paddingTop: 12, borderTop: '1px solid var(--line)', display: 'flex', alignItems: 'center', gap: 12, fontSize: 12, color: (sentinel.data?.inconsistent ?? 0) > 0 ? 'var(--cls-conf-fg)' : 'var(--ink-3)' }}>
          <span>
            和{sentinel.data?.currentModel || '知识库'}对不上的文件：{sentinel.data ? `${sentinel.data.inconsistent} / ${sentinel.data.totalChunks} 份` : '…'}
            {(sentinel.data?.inconsistent ?? 0) > 0 && '　——这几份可能搜不到，或者搜到的是旧内容'}
          </span>
          {(sentinel.data?.inconsistent ?? 0) > 0 && (
            <button className="pbtn" style={{ height: 26, padding: '0 12px', flexShrink: 0 }} disabled={rebuilding}
              onClick={() => void rebuild()}>
              {rebuilding ? '正在送…' : '重新送进知识库'}
            </button>
          )}
        </div>
        {rebuildMsg && <div className="hint" style={{ marginTop: 6 }}>{rebuildMsg}</div>}
      </div>
    </div>
  );
}

// ─── E16 ────────────────────────────────────────────────
function BackupTab() {
  const qc = useQueryClient();
  const status = useQuery({ queryKey: ['backup-status'], queryFn: () => get<BackupStatus>('/api/ops/backup/status') });
  const [running, setRunning] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  const run = async (kind: string) => {
    setRunning(kind);
    setError(null);
    try {
      const r = await post<{ ok: boolean | null; error: string | null }>('/api/ops/backup/run', { kind });
      if (r.ok === false) setError(`${KIND_LABEL[kind]}执行失败：${r.error ?? '未记录原因'}`);
      void qc.invalidateQueries({ queryKey: ['backup-status'] });
      void qc.invalidateQueries({ queryKey: ['ops-alerts'] });
    } catch (err) {
      setError(err instanceof ApiError ? err.message : '执行失败');
    } finally {
      setRunning(null);
    }
  };

  const fmt = (n: number | null) => n == null ? '—' : n >= 1048576 ? `${(n / 1048576).toFixed(1)} MB` : `${Math.max(1, Math.round(n / 1024))} KB`;

  return (
    <div className="sc" style={{ flexGrow: 1, minHeight: 0, padding: '24px 40px 40px' }}>
      <div className="admin-wrap">
        {error && <div style={{ marginBottom: 12 }}><ErrorBox message={error} /></div>}
        {status.isLoading && <Spinner text="载入备份状态…" />}
        {status.data && (
          <>
            <div style={{ fontSize: 13, fontWeight: 600, marginBottom: 8 }}>备份任务</div>
            {status.data.rows.map((r) => (
              <div key={r.kind} className="card" style={{ display: 'flex', alignItems: 'center', gap: 14, padding: '12px 15px', marginBottom: 8 }}>
                <div style={{ width: 90, fontSize: 12.5, fontWeight: 600 }}>{KIND_LABEL[r.kind] ?? r.kind}</div>
                <div style={{ flexGrow: 1, minWidth: 0 }}>
                  {!r.configured && <span className="pill" style={{ background: 'var(--cls-conf-bg)', color: 'var(--cls-conf-fg)', border: '1px solid var(--cls-conf-line)' }}>未配置——异地容灾这条线现在是断的</span>}
                  {r.configured && !r.last && <span className="hint">尚未执行过</span>}
                  {r.last && (
                    <div style={{ display: 'flex', alignItems: 'center', gap: 10, flexWrap: 'wrap' }}>
                      <span className="pill" style={r.last.ok
                        ? { background: '#e6f2ec', color: '#1c6b45', border: '1px solid #c2ded1' }
                        : { background: 'var(--cls-conf-bg)', color: 'var(--cls-conf-fg)', border: '1px solid var(--cls-conf-line)' }}>
                        {r.last.ok ? '成功' : '失败'}
                      </span>
                      <span className="m hint">{formatDateTime(r.last.startedAt)}</span>
                      <span className="m hint">{fmt(r.last.sizeBytes)}</span>
                      {r.last.error && <span style={{ fontSize: 11.5, color: 'var(--cls-conf-fg)' }}>{r.last.error}</span>}
                    </div>
                  )}
                </div>
                <button className="gbtn" style={{ flexShrink: 0 }} disabled={running !== null} onClick={() => void run(r.kind)}>
                  {running === r.kind ? '执行中…' : '立即执行'}
                </button>
              </div>
            ))}

            <div style={{ fontSize: 13, fontWeight: 600, margin: '18px 0 8px' }}>覆盖范围——恢复当天不该有意外</div>
            <div style={{ display: 'flex', gap: 10, flexWrap: 'wrap', marginBottom: 8 }}>
              {[
                ['原始文件', '完整备份', true], ['业务数据库', '完整备份', true], ['配置项', '完整备份', true],
              ].map(([name, note]) => (
                <div key={name as string} style={{ width: 176, padding: '12px 14px', borderRadius: 6, background: '#e6f2ec', border: '1px solid #c2ded1' }}>
                  <div style={{ fontSize: 12.5, fontWeight: 600, color: '#1c6b45' }}>{name}</div>
                  <div style={{ fontSize: 11.5, color: '#1c6b45', marginTop: 2 }}>{note}</div>
                </div>
              ))}
              <div style={{ width: 176, padding: '12px 14px', borderRadius: 6, background: '#eef1f5', border: '1px solid #dde3ea' }}>
                <div style={{ fontSize: 12.5, fontWeight: 600, color: 'var(--ink-2)' }}>向量索引</div>
                <div style={{ fontSize: 11.5, color: 'var(--ink-2)', marginTop: 2 }}>不备份——恢复后由原始文件重建</div>
              </div>
            </div>
            <div className="hint" style={{ lineHeight: 1.7, marginBottom: 20 }}>{status.data.note}</div>

            <RemoteAccessView />
            <RemoteKeysView />
          </>
        )}
      </div>
    </div>
  );
}

interface RemoteKeyRow { id: string; name: string; address: string; username: string | null; displayName: string | null; deviceName: string | null; issuedAt: string | null; revokedAt: string | null }
interface RemoteKeyOverview { doors: number; total: number; free: number; issued: number; revoked: number; items: RemoteKeyRow[] }

/** 桌面客户端（在外面用）的钥匙：提前在云服务器上生成好一批导进来；谁在客户端里第一次登录成功，就自动发一把给他那台电脑。 */
function RemoteKeysView() {
  const qc = useQueryClient();
  const q = useQuery({ queryKey: ['remote-keys'], queryFn: () => get<RemoteKeyOverview>('/api/ops/remote-keys') });
  const [busy, setBusy] = useState(false);
  const [msg, setMsg] = useState<string | null>(null);
  const [err, setErr] = useState<string | null>(null);
  const refresh = () => void qc.invalidateQueries({ queryKey: ['remote-keys'] });

  const importFile = async (file: File) => {
    setBusy(true); setMsg(null); setErr(null);
    try {
      let body: unknown;
      try { body = JSON.parse(await file.text()); } catch { throw new Error('这不是钥匙文件（要选 rtqen-keys-import.json）'); }
      const r = await post<{ doors: number; keys: number; skipped: number }>('/api/ops/remote-keys/import', body);
      setMsg(`导入了门铃钥匙 ${r.doors} 把、备用钥匙 ${r.keys} 把${r.skipped > 0 ? `；${r.skipped} 把以前导入过，跳过了` : ''}`);
      refresh();
    } catch (e) {
      setErr(e instanceof Error ? e.message : '没导入成');
    } finally { setBusy(false); }
  };
  const revoke = async (k: RemoteKeyRow) => {
    if (!window.confirm(`收回「${k.displayName ?? k.username ?? k.name}」在「${k.deviceName ?? '那台电脑'}」上的钥匙？收回后那台电脑马上连不进来，这把钥匙也不会再发给别人。`)) return;
    setErr(null); setMsg(null);
    try { await post(`/api/ops/remote-keys/${k.id}/revoke`); refresh(); } catch (e) { setErr(e instanceof ApiError ? e.message : '没收回成'); }
  };
  const d = q.data;
  const time = (t: string | null) => (t ? formatDateTime(t) : '');
  return (
    <>
      <div style={{ fontSize: 13, fontWeight: 600, margin: '22px 0 8px' }}>桌面客户端的钥匙</div>
      <div className="hint" style={{ lineHeight: 1.7, marginBottom: 10 }}>
        同事在外面用 RTQEN 客户端，第一次用账号和口令登录成功后，这里自动发一把钥匙给他那台电脑，以后那台电脑一直用这一把。人走了、电脑丢了就在下面收回。
      </div>
      {q.isLoading && <Spinner />}
      {q.error && <ErrorBox message={q.error instanceof Error ? q.error.message : '读不出来'} />}
      {d && (
        <div style={{ display: 'flex', alignItems: 'center', gap: 14, marginBottom: 10, fontSize: 12.5 }}>
          {d.total === 0 && d.doors === 0
            ? <span>还没有导入钥匙，客户端现在登录不了。</span>
            : <span>备用钥匙 {d.total} 把：已发 {d.issued}，收回 {d.revoked}，还剩 <b>{d.free}</b> 把；门铃钥匙 {d.doors} 把</span>}
          <div style={{ flexGrow: 1 }} />
          <label className="gbtn" style={{ flexShrink: 0, cursor: busy ? 'default' : 'pointer', opacity: busy ? 0.6 : 1 }}>
            {busy ? '导入中…' : '导入钥匙文件'}
            <input type="file" accept=".json,application/json" hidden disabled={busy}
              onChange={(e) => { const f = e.target.files?.[0]; e.target.value = ''; if (f) void importFile(f); }} />
          </label>
        </div>
      )}
      {msg && <InfoBox>{msg}</InfoBox>}
      {err && <div className="hint" style={{ color: 'var(--cls-conf)', marginBottom: 8 }}>{err}</div>}
      {d && d.free > 0 && d.free <= 10 && <div className="hint" style={{ color: 'var(--cls-int)', marginBottom: 8 }}>备用钥匙快发完了，要到云服务器上再生成一批导进来。</div>}
      {d?.items.map((k) => (
        <div key={k.id} style={{ display: 'flex', alignItems: 'center', gap: 12, padding: '8px 0', borderBottom: '1px solid var(--line-soft)', fontSize: 12.5, opacity: k.revokedAt ? 0.55 : 1 }}>
          <span style={{ width: 130 }}>{k.displayName ?? k.username ?? '—'}</span>
          <span className="hint" style={{ width: 200, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>{k.deviceName ?? '—'}</span>
          <span className="m hint" style={{ width: 90 }}>{k.address}</span>
          <div style={{ flexGrow: 1 }} />
          <span className="m hint">{k.revokedAt ? `${time(k.revokedAt)} 收回` : `${time(k.issuedAt)} 发出`}</span>
          {!k.revokedAt && <button className="gbtn" style={{ flexShrink: 0 }} onClick={() => void revoke(k)}>收回</button>}
        </div>
      ))}
      <LanUrlRow />
      <ClientVersionRow />
    </>
  );
}

/** 公司服务器在内网的地址：填了以后，客户端在公司里同步资料夹直接连内网，不绕中转。 */
function LanUrlRow() {
  const qc = useQueryClient();
  const q = useQuery({ queryKey: ['remote-lan'], queryFn: () => get<{ url: string }>('/api/ops/remote-keys/lan') });
  const [text, setText] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [msg, setMsg] = useState<string | null>(null);
  const [err, setErr] = useState<string | null>(null);
  const saved = q.data?.url ?? '';
  const value = text ?? saved;
  // 管理员现在就是从公司内网打开的后台时，地址栏里的就是内网地址；在客户端里（127.0.0.1）打开的不是
  const here = window.location.protocol === 'http:' && !['127.0.0.1', 'localhost'].includes(window.location.hostname) ? window.location.origin : '';
  const save = async (url: string) => {
    setBusy(true); setMsg(null); setErr(null);
    try {
      const r = await put<{ url: string }>('/api/ops/remote-keys/lan', { url });
      setText(null);
      setMsg(r.url ? `存好了。客户端在公司里同步资料夹会直接连 ${r.url}` : '清掉了。客户端同步资料夹一直走中转');
      void qc.invalidateQueries({ queryKey: ['remote-lan'] });
    } catch (e) {
      setErr(e instanceof ApiError ? e.message : '没存成');
    } finally { setBusy(false); }
  };
  return (
    <>
      <div style={{ fontSize: 13, fontWeight: 600, margin: '22px 0 8px' }}>在公司里直连内网</div>
      <div className="hint" style={{ lineHeight: 1.7, marginBottom: 10 }}>
        客户端同步资料夹平时经中转走，比较慢。把这台服务器在公司内网的地址填在这里，同事人在公司时客户端就直接连内网；在外面照旧走中转，不用他们自己切换。客户端会先确认对面确实是这台服务器，才把登录状态交过去。空着就是一直走中转。
      </div>
      {q.error && <ErrorBox message={q.error instanceof Error ? q.error.message : '读不出来'} />}
      <div style={{ display: 'flex', alignItems: 'center', gap: 10, marginBottom: 10 }}>
        <input className="m" style={{ flexGrow: 1, maxWidth: 360, height: 30, padding: '0 10px', border: '1px solid var(--line)', borderRadius: 6, fontSize: 12.5 }}
          placeholder="http://192.168.1.20:8080" value={value} disabled={busy || q.isLoading}
          onChange={(e) => setText(e.target.value)} />
        <button className="pbtn" style={{ height: 30, padding: '0 16px', flexShrink: 0 }} disabled={busy || q.isLoading || value.trim() === saved} onClick={() => void save(value.trim())}>保存</button>
        {here && here !== saved && <button className="gbtn" style={{ flexShrink: 0 }} disabled={busy} onClick={() => void save(here)}>用现在这个地址（{here}）</button>}
      </div>
      {msg && <InfoBox>{msg}</InfoBox>}
      {err && <div className="hint" style={{ color: 'var(--cls-conf)', marginBottom: 8 }}>{err}</div>}
    </>
  );
}

/** 客户端最新的版本号：填了以后，用着更旧版本的人在客户端里会看到一条更新提醒。 */
function ClientVersionRow() {
  const qc = useQueryClient();
  const q = useQuery({ queryKey: ['client-latest'], queryFn: () => get<{ version: string; note: string }>('/api/remote/client') });
  const mine = useClientVersion();
  const [version, setVersion] = useState<string | null>(null);
  const [note, setNote] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [msg, setMsg] = useState<string | null>(null);
  const [err, setErr] = useState<string | null>(null);
  const saved = q.data ?? { version: '', note: '' };
  const v = version ?? saved.version;
  const n = note ?? saved.note;
  const save = async (nextVersion: string) => {
    setBusy(true); setMsg(null); setErr(null);
    try {
      const r = await put<{ version: string; note: string }>('/api/ops/remote-keys/client', { version: nextVersion, note: n.trim() });
      setVersion(null); setNote(null);
      setMsg(r.version ? `存好了。客户端比 ${r.version} 旧的人，一小时内会在客户端里看到更新提醒` : '清掉了。不再提醒更新');
      void qc.invalidateQueries({ queryKey: ['client-latest'] });
    } catch (e) {
      setErr(e instanceof ApiError ? e.message : '没存成');
    } finally { setBusy(false); }
  };
  const field = { height: 30, padding: '0 10px', border: '1px solid var(--line)', borderRadius: 6, fontSize: 12.5 };
  return (
    <>
      <div style={{ fontSize: 13, fontWeight: 600, margin: '22px 0 8px' }}>客户端更新提醒</div>
      <div className="hint" style={{ lineHeight: 1.7, marginBottom: 10 }}>
        把新的安装包发给同事以后，在这里填上新版本的版本号（客户端菜单「关于」里显示的那个）。还在用旧版的人会在客户端顶上看到一条提醒，换上新版就没有了；已经发出去的旧客户端也能看到。空着就是不提醒。
      </div>
      {q.error && <ErrorBox message={q.error instanceof Error ? q.error.message : '读不出来'} />}
      <div style={{ display: 'flex', alignItems: 'center', gap: 10, marginBottom: 8, flexWrap: 'wrap' }}>
        <input className="m" style={{ ...field, width: 130 }} aria-label="最新的版本号"
          placeholder="2026.12.28" value={v} disabled={busy || q.isLoading} onChange={(e) => setVersion(e.target.value)} />
        <input style={{ ...field, flexGrow: 1, minWidth: 220, maxWidth: 420 }} aria-label="去哪拿新版" maxLength={200}
          placeholder="去哪拿新版，比如：到钉钉群的群文件里下载（不填就写「请向管理员要新的安装包」）" value={n} disabled={busy || q.isLoading} onChange={(e) => setNote(e.target.value)} />
        <button className="pbtn" style={{ height: 30, padding: '0 16px', flexShrink: 0 }}
          disabled={busy || q.isLoading || (v.trim() === saved.version && n.trim() === saved.note)} onClick={() => void save(v.trim())}>保存</button>
        {mine && mine !== saved.version && <button className="gbtn" style={{ flexShrink: 0 }} disabled={busy} onClick={() => void save(mine)}>用我现在这一版（{mine}）</button>}
      </div>
      {msg && <InfoBox>{msg}</InfoBox>}
      {err && <div className="hint" style={{ color: 'var(--cls-conf)', marginBottom: 8 }}>{err}</div>}
    </>
  );
}

function RemoteAccessView() {
  const q = useQuery({
    queryKey: ['remote-access'],
    queryFn: () => get<{ bindings: { terminalId: string; name: string | null; isActive: boolean; lastSeenAt: string | null; lastIp: string | null; username?: string; displayName?: string }[] }>('/api/ops/remote-access'),
  });
  const bindings = (q.data as { bindings?: { terminalId: string; name: string | null; isActive: boolean; lastSeenAt: string | null; lastIp: string | null; username?: string; displayName?: string }[] } | undefined)?.bindings ?? [];
  return (
    <>
      <div style={{ fontSize: 13, fontWeight: 600, marginBottom: 8 }}>远程接入（终端绑定）</div>
      {bindings.length === 0 && <div className="hint">没有绑定过终端的账号——绑定过的员工账号只允许从绑定终端接入（FR-9.7）。</div>}
      {bindings.map((b) => (
        <div key={b.terminalId} style={{ display: 'flex', alignItems: 'center', gap: 12, padding: '8px 0', borderBottom: '1px solid var(--line-soft)', fontSize: 12.5 }}>
          <span className="m" style={{ width: 160 }}>{b.terminalId}</span>
          <span style={{ width: 130 }}>{b.displayName ?? b.username ?? '—'}</span>
          <span className="hint">{b.name ?? '—'}</span>
          <div style={{ flexGrow: 1 }} />
          <span className="m hint">{b.lastSeenAt ? formatDateTime(b.lastSeenAt) : '未接入过'}</span>
          <span className="m hint">{b.lastIp ?? ''}</span>
        </div>
      ))}
    </>
  );
}
