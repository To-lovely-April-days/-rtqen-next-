// 助手在这台电脑上干活：输入框上面的那一条、输入框里的小标签、第一次打开的说明、确认卡。
// 该显示什么、能不能发由 lib/local.ts 的 localView 定，这里只管画。
import { useEffect, useLayoutEffect, useRef, useState } from 'react';
import type { KeyboardEvent } from 'react';
import { Icon } from '../../components/Icons';
import { Btn, Notice, Tag } from '../../components/Kit';
import type { AskSpec } from '../../lib/types';
import { ALLOW_LABEL, REJECT_LABEL, lineCount, visible } from '../../lib/local';
import type { LocalAction, LocalBar, LocalCmd, LocalOption, LocalView } from '../../lib/local';
import './local.css';

/** 电脑（Lucide 的 monitor）；公用的图标表里没有这一枚。 */
export function PcIcon({ size = 15 }: { size?: number }) {
  return (
    <svg width={size} height={size} viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth={1.8} strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <rect width="20" height="14" x="2" y="3" rx="2" /><path d="M8 21h8" /><path d="M12 17v4" />
    </svg>
  );
}

/** 输入框上面的一条：下载、连接、挑文件夹、出错、在别的电脑上。 */
export function LocalBarView({ bar, error, pending, onAct, onCloseError }: {
  bar: LocalBar | null; error: string | null; pending: LocalCmd | null; onAct: (cmd: LocalCmd) => void; onCloseError: () => void;
}) {
  if (!bar && !error) return null;
  return (
    <div className="lc-bar" role="status">
      {error && <Notice tone="warn" icon="warn" title={error} action={<Btn kind="text" onClick={onCloseError}>知道了</Btn>} />}
      {bar && (
        <Notice tone={bar.tone} icon={bar.icon}
          title={<>{bar.title}{bar.wait && <span className="comet lc-wait" aria-hidden="true" />}</>}
          detail={bar.progress != null
            ? <i className="lc-prog" role="progressbar" aria-label="下载进度" aria-valuemin={0} aria-valuemax={100} aria-valuenow={Math.round(bar.progress * 100)}><i style={{ width: `${bar.progress * 100}%` }} /></i>
            : bar.detail}
          action={bar.act && <Btn kind={bar.act.cmd === 'download/cancel' ? 'ghost' : 'pri'} disabled={!!pending} onClick={() => onAct(bar.act!.cmd)}>
            {pending === bar.act.cmd && pending === 'folder' ? '在弹出的窗口里选…' : bar.act.label}
          </Btn>} />
      )}
    </div>
  );
}

/** 输入框里的小标签「这台电脑 · 文件夹名」：点名字换文件夹，点 × 这条新对话就在服务器上跑。 */
export function LocalChip({ chip, pending, onPick, onRemove }: {
  chip: NonNullable<LocalView['chip']>; pending: LocalCmd | null; onPick: () => void; onRemove: () => void;
}) {
  const body = <><PcIcon size={13} /><i>这台电脑</i>{chip.text && <><i aria-hidden="true">·</i><span className="chipx-n">{chip.text}</span></>}</>;
  if (chip.fixed) return <span className="chipx lc-chip" title={chip.title}>{body}</span>;
  return (
    <span className="chipx lc-chip" title={chip.title}>
      <button type="button" className="lc-pick" disabled={pending === 'folder'} onClick={onPick} aria-label={chip.title}>{body}</button>
      <button type="button" aria-label="不在这台电脑上跑，这条对话在服务器上跑" title="去掉，这条对话在服务器上跑" onClick={onRemove}><Icon name="x" size={12} stroke={2.2} /></button>
    </span>
  );
}

/** 第一次点「在这台电脑上跑」：先说清楚两件事，确认了才打开。 */
export function LocalIntro({ onOk, onClose }: { onOk: () => void; onClose: () => void }) {
  useEffect(() => {
    const esc = (e: globalThis.KeyboardEvent) => { if (e.key === 'Escape') onClose(); };
    window.addEventListener('keydown', esc);
    return () => window.removeEventListener('keydown', esc);
  }, [onClose]);
  return (
    <div className="modal-mask" onMouseDown={(e) => { if (e.target === e.currentTarget) onClose(); }}>
      <div className="modal-box lc-intro" role="dialog" aria-modal="true" aria-labelledby="lc-intro-t">
        <b id="lc-intro-t"><PcIcon size={16} />让助手在这台电脑上跑</b>
        <ul>
          <li>助手能在这台电脑上读写文件、跑命令，默认在你选的文件夹里干活。跑命令、改文件每次都会先问你。</li>
          <li>查到的公司资料会留在这台电脑上，不加密。</li>
        </ul>
        <div className="lc-intro-b"><Btn size="md" onClick={onClose}>先不开</Btn><Btn size="md" kind="pri" onClick={onOk}>打开</Btn></div>
      </div>
    </div>
  );
}

/** 等宽的一框原文：只当纯文字画，换行照原样；放不下时能滚，并写明「往下还有」。 */
function Raw({ label, text }: { label: string; text: string }) {
  const box = useRef<HTMLPreElement>(null);
  const [more, setMore] = useState(false);
  const shown = visible(text);
  useLayoutEffect(() => {
    const el = box.current;
    if (!el) return;
    const look = () => setMore(el.scrollHeight - el.clientHeight - el.scrollTop > 4);
    look();
    const ro = new ResizeObserver(look);
    ro.observe(el);
    el.addEventListener('scroll', look);
    return () => { ro.disconnect(); el.removeEventListener('scroll', look); };
  }, [shown]);
  return (
    <div className="lc-raw">
      <div className="lc-raw-h"><span>{label}</span><span className="m">{shown ? `共 ${lineCount(shown)} 行` : '空的'}</span></div>
      <pre ref={box} tabIndex={0} aria-label={label}>{shown}</pre>
      {more && <div className="lc-more"><Icon name="down" size={12} />往下还有，滚动看完</div>}
    </div>
  );
}

const DOES: Record<LocalAction['kind'], string> = { shell: '跑一条命令', write: '写一个文件', edit: '改一个文件', other: '做一件事' };

/** 确认卡：助手要在这台电脑上跑命令、写文件、改文件。只有两个按钮，点了就发；回车不算同意。 */
export function LocalAskCard({ ask, action: a, active, blocked, away, dead, onAnswer }: {
  ask: AskSpec; action: LocalAction; active: boolean;
  /** 不在那台电脑上、或线没连着：只能看 */
  blocked: boolean;
  away: boolean;
  /** 这张卡已经作废了，为什么 */
  dead?: string;
  onAnswer: (option: LocalOption) => void;
}) {
  // 一张答完马上出下一张时，手快的第二下会落在新卡的按钮上：刚出来的半秒多不收
  const [armed, setArmed] = useState(false);
  useEffect(() => { const t = setTimeout(() => setArmed(true), 700); return () => clearTimeout(t); }, []);
  const live = active && !dead;
  const off = !armed || blocked;
  const noEnter = (e: KeyboardEvent) => { if (e.key === 'Enter') e.preventDefault(); };
  const result = dead ?? (ask.answered === ALLOW_LABEL ? '你允许了这一次' : ask.answered === REJECT_LABEL ? '你没有允许' : '没有点允许，这一步没有做');
  return (
    <section className={'ask-card lc-ask' + (live ? '' : ' done')} aria-label="需要你确认">
      <div className="ask-hd">
        <span className="ask-ic"><PcIcon /></span>
        <b>{live ? '要' : ''}在「{visible(a.deviceName)}」上{DOES[a.kind] ?? DOES.other}{live ? '，允许吗？' : ''}</b>
        {live && a.waiting > 0 && <span className="hint">后面还有 {a.waiting} 件</span>}
      </div>
      <div className="lc-body">
        {a.kind !== 'shell' && a.kind !== 'write' && a.kind !== 'edit' && <p className="lc-q">{visible(ask.question)}</p>}
        {(a.outside || a.truncated) && (
          <div className="lc-tags">
            {a.outside && <Tag kind="warn">不在工作文件夹里</Tag>}
            {a.truncated && <Tag kind="warn">内容太长，只显示前面一部分</Tag>}
          </div>
        )}
        {a.command != null && <Raw label={a.kind === 'shell' ? '命令' : '参数'} text={a.command} />}
        {a.path != null && <Raw label="文件" text={a.path} />}
        {a.content != null && <Raw label="内容" text={a.content} />}
        {a.before != null && <Raw label="改前" text={a.before} />}
        {a.after != null && <Raw label="改后" text={a.after} />}
        {a.folder && <div className="lc-dir">工作文件夹 <span className="m">{visible(a.folder)}</span></div>}
      </div>
      {live ? (
        <div className="ask-ft lc-ft">
          <span className="hint">{away ? '请在那台电脑的 RTQEN 里回答' : blocked ? '这台电脑没连着，现在不能回答' : ''}</span>
          <Btn size="md" disabled={off} onKeyDown={noEnter} onClick={() => onAnswer('reject_once')}>{REJECT_LABEL}</Btn>
          <Btn size="md" disabled={off} onKeyDown={noEnter} onClick={() => onAnswer('allow_once')}>{ALLOW_LABEL}</Btn>
        </div>
      ) : <div className="ask-answered hint">{result}</div>}
    </section>
  );
}
