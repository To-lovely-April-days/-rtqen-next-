// 选「谁能查到」的弹窗，和它要用的选部门、小标签。资料夹和后台「资料管理」共用。
import React, { useEffect, useMemo, useState } from 'react';
import type { DocVisibility, DriveDept } from '../../lib/types';
import { Icon } from '../../components/Icons';
import { SCOPE_ICON, errText, scopeText, type Share } from './scope';
import '../../styles/drive.css';

/** 弹窗：标题、内容、按钮。Esc、点外面关。 */
export function Dialog({ title, children, actions, onClose, width = 380 }: {
  title: string; children: React.ReactNode; actions: React.ReactNode; onClose: () => void; width?: number;
}) {
  useEffect(() => {
    const esc = (e: KeyboardEvent) => { if (e.key === 'Escape') onClose(); };
    window.addEventListener('keydown', esc);
    return () => window.removeEventListener('keydown', esc);
  }, [onClose]);
  return (
    <div className="modal-mask" onClick={onClose}>
      <div className="dv-dlg" style={{ width }} onClick={(e) => e.stopPropagation()} role="dialog" aria-label={title}>
        <b className="dv-dlg-t">{title}</b>
        <div className="dv-dlg-b">{children}</div>
        <div className="dv-dlg-a">{actions}</div>
      </div>
    </div>
  );
}

export function ScopeTag({ v, names }: { v: DocVisibility; names?: string[] }) {
  return <span className="dv-scope"><Icon name={SCOPE_ICON[v]} size={13} /><span className="dv-ell">{scopeText(v, names)}</span></span>;
}

/** 选部门：按组织架构勾；勾了上级就含下面所有部门（下面的自动勾上、不能单独去掉）。 */
export function DeptPicker({ depts, value, myDeptId, library, onOk, onClose }: {
  depts: DriveDept[]; value: string[]; myDeptId: string | null; library?: boolean; onOk: (ids: string[]) => void; onClose: () => void;
}) {
  const [sel, setSel] = useState<Set<string>>(() => new Set(value));
  const [q, setQ] = useState('');
  const byId = useMemo(() => new Map(depts.map((d) => [d.id, d])), [depts]);
  const kids = useMemo(() => {
    const m = new Map<string | null, DriveDept[]>();
    for (const d of depts) { const k = d.parentId && byId.has(d.parentId) ? d.parentId : null; m.set(k, [...(m.get(k) ?? []), d]); }
    return m;
  }, [depts, byId]);
  const covered = (id: string) => { for (let p = byId.get(id)?.parentId ?? null; p; p = byId.get(p)?.parentId ?? null) if (sel.has(p)) return true; return false; };
  const toggle = (id: string) => setSel((s) => {
    const n = new Set(s);
    if (n.has(id)) n.delete(id);
    else {
      n.add(id);
      const stack = [...(kids.get(id) ?? [])];   // 勾了上级，下面单独勾的就不用记了
      while (stack.length) { const c = stack.pop()!; n.delete(c.id); stack.push(...(kids.get(c.id) ?? [])); }
    }
    return n;
  });
  const total = (id: string): number => (byId.get(id)?.members ?? 0) + (kids.get(id) ?? []).reduce((n, c) => n + total(c.id), 0);
  const line = (d: DriveDept, depth: number) => {
    const cov = covered(d.id);
    const on = sel.has(d.id) || cov;
    return (
      <label key={d.id} className={'dv-dp-r' + (on ? ' on' : '')} style={{ paddingLeft: 8 + depth * 18 }}>
        <input type="checkbox" checked={on} disabled={cov} onChange={() => toggle(d.id)} />
        <span className="dv-ell">{d.name}</span>{d.id === myDeptId && <small>你所在的部门</small>}<em>{total(d.id)} 人</em>
      </label>
    );
  };
  const rows: React.ReactNode[] = [];
  const key = q.trim();
  if (key) depts.filter((d) => d.name.includes(key)).forEach((d) => rows.push(line(d, 0)));
  else { const walk = (parent: string | null, depth: number) => { for (const d of kids.get(parent) ?? []) { rows.push(line(d, depth)); walk(d.id, depth + 1); } }; walk(null, 0); }
  const chosen = [...sel].map((id) => byId.get(id)).filter((d): d is DriveDept => !!d);
  return (
    <Dialog title="分享给哪些部门" width={480} onClose={onClose} actions={<>
      <button type="button" className="gbtn dv-b" onClick={onClose}>取消</button>
      <button type="button" className="pbtn dv-b" disabled={sel.size === 0} onClick={() => onOk([...sel])}>确定</button>
    </>}>
      <label className="dv-search wide"><Icon name="search" size={15} /><input placeholder="找部门" value={q} onChange={(e) => setQ(e.target.value)} autoFocus /></label>
      <div className="dv-dp">{rows.length > 0 ? rows : <div className="dv-empty" style={{ padding: '24px 0' }}>没找到这个部门</div>}</div>
      <div className="dv-chips-row"><span className="dv-muted">已选 {chosen.length} 个部门：</span>
        {chosen.map((d) => <span key={d.id} className="dv-chip">{d.name}<button type="button" aria-label={`去掉${d.name}`} onClick={() => toggle(d.id)}><Icon name="x" size={12} /></button></span>)}
      </div>
      <div className="dv-hintline">勾上级部门就是它下面所有部门。{library ? '上传的人和他的部门主管' : '你和你的部门主管'}始终能查到。</div>
    </Dialog>
  );
}

/** 选谁能查到：仅自己 / 本部门 / 指定部门 / 全公司。没分享的不用审；第一次分享出去要主管审过，别人才看得到。 */
export function ScopeDialog({ title, value, depts, myDeptId, myDeptName, library, forUpload, review, olderLive, auto, approver, onOk, onClose }: {
  title: string; value: Share; depts: DriveDept[]; myDeptId: string | null; myDeptName: string | null;
  /** 资料管理员给资料库里的一份定：只有「全公司」「指定部门」两种 */
  library?: boolean;
  /** 定的是「以后传上去的」，不是某一份现成的文件 */
  forUpload?: boolean;
  /** 这份现在审到哪了：Pending / Approved / Rejected */
  review?: string;
  /** 这是新版本，旧版还在给人看：换范围旧版立刻跟着变 */
  olderLive?: boolean;
  /** 自己就是主管，分享不用审；不是的话交给谁审（空的是系统管理员） */
  auto?: boolean; approver?: string | null;
  onOk: (s: Share) => Promise<void> | void; onClose: () => void;
}) {
  const [v, setV] = useState<DocVisibility>(value.v);
  const [ids, setIds] = useState<string[]>(value.ids);
  const [picking, setPicking] = useState(false);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  const names = ids.map((id) => depts.find((d) => d.id === id)?.name ?? '').filter((n) => n);
  const opts: [DocVisibility, string, string][] = library ? [
    ['Company', '全公司', '所有员工都能查（客户门户看不到）'],
    ['Departments', '指定部门', '只给选的部门（含它们下面的部门）'],
  ] : [
    ['Owner', '仅自己', '不分享，主管也看不到，不用审'],
    ['Department', '本部门', `${myDeptName ?? '你所在部门'}的人都能查`],
    ['Departments', '指定部门', '选几个部门（含它们下面的部门）'],
    ['Company', '全公司', '所有员工都能查（客户门户看不到）'],
  ];
  const older = olderLive ? '还在用的旧版立刻按新的范围能查到。' : '';
  const hint = library ? '改了立刻生效。上传的人和他的部门主管始终能查到。'
    : v === 'Owner' ? (forUpload || value.v === 'Owner' ? '只有你自己能看、能在助手里查到。以后随时能分享。' : '收回以后只有你自己能看，立刻生效。')
      : value.v !== 'Owner' && review === 'Pending' ? '还在等审核，通过后按新的范围能查到。' + older
        : value.v !== 'Owner' && review === 'Rejected' ? '这份被驳回了，换范围不会重新送审。要再交审，先改回「仅自己」再分享，或者换新版本。' + older
      : auto ? '立刻生效，你是部门主管，不用审。'
        : forUpload || value.v === 'Owner' ? `要${approver ?? '系统管理员'}审核通过，同事才看得到；没通过之前只有你自己和审核的人能看。`
          : '已经分享着的，换个范围不用重新审。';
  const ok = async () => {
    if (v === 'Departments' && ids.length === 0) { setPicking(true); return; }
    setBusy(true); setErr(null);
    try { await onOk({ v, ids: v === 'Departments' ? ids : [], names: v === 'Departments' ? names : [] }); onClose(); }
    catch (e) { setErr(errText(e, '没改成')); } finally { setBusy(false); }
  };
  return (
    <>
      <Dialog title={title} width={430} onClose={onClose} actions={<>
        <button type="button" className="gbtn dv-b" onClick={onClose}>取消</button>
        <button type="button" className="pbtn dv-b" disabled={busy} onClick={() => void ok()}>确定</button>
      </>}>
        <div className="dv-radios">
          {opts.map(([k, t, sub]) => (
            <button key={k} type="button" className={'dv-radio' + (v === k ? ' on' : '')} onClick={() => { setV(k); if (k === 'Departments' && ids.length === 0) setPicking(true); }}>
              <i /><span><b className="dv-radio-t"><Icon name={SCOPE_ICON[k]} size={14} />{t}</b><em>{sub}</em></span>
            </button>
          ))}
        </div>
        {v === 'Departments' && (
          <div className="dv-chips-row" style={{ marginTop: 10 }}>
            {names.map((n) => <span key={n} className="dv-chip">{n}</span>)}
            <button type="button" className="dv-link u" onClick={() => setPicking(true)}>{ids.length > 0 ? '改选部门' : '选部门'}</button>
          </div>
        )}
        <div className="dv-hintline">{hint}</div>
        {err && <div className="dv-err">{err}</div>}
      </Dialog>
      {picking && <DeptPicker depts={depts} value={ids} myDeptId={myDeptId} library={library} onClose={() => setPicking(false)}
        onOk={(x) => { setIds(x); setV('Departments'); setPicking(false); }} />}
    </>
  );
}
