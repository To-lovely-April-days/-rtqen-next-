// 系统设置共用的几样：一块（标题 + 若干行）、一行（左边名字和一句说明，右边控件）、开关。样子和「助手工具」那页一致。
import type { ReactNode } from 'react';

export function SetCard({ id, title, note, children }: { id?: string; title: string; note?: ReactNode; children: ReactNode }) {
  return (
    <section id={id} className="dash-card set-card st-sec">
      <div className="tl-hd"><b>{title}</b>{note && <span className="dash-muted">{note}</span>}</div>
      {children}
    </section>
  );
}

export function SetRow({ name, desc, children }: { name: ReactNode; desc?: ReactNode; children?: ReactNode }) {
  return (
    <div className="tl-row set-row">
      <div className="tl-main"><b>{name}</b>{desc && <span className="tl-desc">{desc}</span>}</div>
      <div className="set-ctl">{children}</div>
    </div>
  );
}

export function SetSwitch({ label, on, disabled, onFlip }: { label: string; on: boolean; disabled?: boolean; onFlip: (on: boolean) => void }) {
  return (
    <button type="button" role="switch" aria-checked={on} aria-label={label} className={'tl-sw' + (on ? ' on' : '')} disabled={disabled}
      onClick={() => onFlip(!on)}><i /></button>
  );
}
