// 上传文件：只要选文件、放进哪个资料库、密级（有默认值），标题可不填。
// 以前那张要填客户、年份、设备类型、文档类别、项目编号的信息表已经去掉了。
import React, { useRef, useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { get, upload, ApiError } from '../../lib/api';
import { KB_TIER_LABEL } from '../../lib/types';
import type { KbRow, MyFilesContext } from '../../lib/types';
import { ErrorBox } from '../../components/Common';
import { useAuth } from '../../lib/auth';
import { KbMultiSelect } from '../../components/KbMultiSelect';
import { chosenLevel } from '../../lib/uploadChoice';
import type { KbChoice } from '../../components/KbMultiSelect';

const MAX_FILES = 20;
const baseName = (name: string) => name.replace(/\.[^.]+$/, '');

/** staff：员工在「资料夹」里上传，传完交部门主管审（主管自己传的直接通过）。
 * admin：后台资料管理里上传，传完不自动解析。两边填的东西一样，一次都能传多份。 */
export default function UploadModal({ kbs = [], onClose, onUploaded, mode = 'admin', initialFiles }: {
  kbs?: KbRow[];
  onClose: () => void;
  onUploaded: () => void;
  mode?: 'admin' | 'staff';
  /** 拖进页面的文件：打开时直接带上。 */
  initialFiles?: File[];
}) {
  const staff = mode === 'staff';
  const hq = !!useAuth().profile?.isHeadquarters;   // 自己就是总部：共享库也在这里直接传
  const [files, setFiles] = useState<File[]>(() => (initialFiles ?? []).slice(0, MAX_FILES));
  const file = files[0] ?? null;
  const [progress, setProgress] = useState('');
  // 资料库可多选：第一个是主库，其余一起挂上（只存一份、只审一次、只解析一次）。null = 还没动过，员工默认选第一个库
  const [kbPick, setKbPick] = useState<string[] | null>(null);
  // 密级：null = 还没动过，用默认值
  const [levelPick, setLevelPick] = useState<string | null>(null);
  const [title, setTitle] = useState(() => (initialFiles?.[0] ? baseName(initialFiles[0].name) : ''));
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const fileRef = useRef<HTMLInputElement>(null);

  // 后台也要问一次：默认密级是系统设置里定的，界面不写死
  const ctxQ = useQuery({ queryKey: ['my-files-context'], queryFn: () => get<MyFilesContext>('/api/my-files/context') });
  const kbIds = kbPick ?? (staff && ctxQ.data?.kbs.length ? [ctxQ.data.kbs[0].id] : []);
  const pickedTiers = kbIds.map((id) => kbs.find((k) => k.id === id)?.tier);
  // 后台：多选时只能都是内部库（公开库走审定发布）；选了公开库、共享库就只能选它一个
  const kbChoices: KbChoice[] = staff
    ? (ctxQ.data?.kbs ?? []).map((k) => ({ id: k.id, name: k.name, note: k.description, count: `${k.docCount} 份` }))
    : kbs.filter((k) => hq || k.tier !== 'Shared').map((k) => ({
        id: k.id, name: `${k.name}（${KB_TIER_LABEL[k.tier]}）`, note: k.description,
        count: `${k.docCount} 份`,
        disabled: !kbIds.includes(k.id) && kbIds.length > 0 && (k.tier !== 'Private' || pickedTiers.some((t) => t !== 'Private'))
          ? hq ? '公开库、共享库只能单独选：同时放进多个库时只能选内部库' : '公开库只能单独选：同时放进多个库时只能选内部库' : null,
      }));
  // 默认密级由服务器给（系统设置里的「上传默认密级」）。员工只能选自己看得到的档，后台三档都能选。
  // 默认值还没拿到或拿不到时是空的：要自己选了才能传，不替人决定
  const { value: classification, levels } = chosenLevel(levelPick, ctxQ.data, staff);
  const ready = files.length > 0 && kbIds.length > 0 && !!classification;

  const submit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!ready) return;
    setBusy(true);
    setError(null);
    // 一份一份传，哪份失败就停在哪份，前面成功的已经交上去了
    for (let i = 0; i < files.length; i++) {
      const f = files[i];
      setProgress(files.length > 1 ? `${i + 1} / ${files.length}` : '');
      const form = new FormData();
      form.append('file', f);
      kbIds.forEach((id) => form.append('kbIds', id));
      form.append('classification', classification);
      if (files.length === 1 && title.trim() && title.trim() !== baseName(f.name)) form.append('title', title.trim());
      try {
        await upload(staff ? '/api/my-files' : '/api/documents', form);
      } catch (err) {
        const why = err instanceof ApiError ? err.message : '上传失败，请稍后重试';
        setError(files.length > 1 ? `「${f.name}」没传上：${why}${i > 0 ? `（前面 ${i} 份已经传好）` : ''}` : why);
        setFiles(files.slice(i));
        setBusy(false);
        setProgress('');
        return;
      }
    }
    setBusy(false);
    setProgress('');
    onUploaded();
  };

  const fl: React.CSSProperties = { fontSize: 11.5, color: 'var(--ink-2)', marginBottom: 5 };
  const req = <span style={{ color: 'var(--cls-conf-fg)' }}> *</span>;
  const fi: React.CSSProperties = { height: 28, width: '100%', padding: '0 9px', background: 'var(--panel)', border: '1px solid var(--line-strong)', borderRadius: 4, fontSize: 12.5, fontFamily: 'var(--font)' };
  const afterSubmit = staff
    ? (ctxQ.data?.autoApprove
        ? '你是部门主管，上传后直接通过并自动解析，同事就能问到了。'
        : `提交后由${ctxQ.data?.approverName ? `你的部门主管（${ctxQ.data.approverName}）` : '系统管理员'}审核，通过后自动解析，同事就能问到了。`)
    : '选好文件、资料库和密级就能上传。上传后不会自动解析，要在列表里点「解析」。';
  const footHint = busy && progress ? `正在上传 ${progress}…`
    : files.length === 0 ? '还没选文件'
    : kbIds.length === 0 ? '还没选放进哪个资料库'
    : !classification ? (ctxQ.isLoading ? '正在读取默认密级…' : '还没选密级')
    : staff ? (ctxQ.data?.autoApprove ? '可以提交了，提交后直接入库' : `可以提交了，提交后等${ctxQ.data?.approverName ?? '管理员'}审核`)
    : '可以上传了';

  return (
    <div style={{ position: 'fixed', inset: 0, background: 'rgba(28,37,48,.4)', display: 'flex', alignItems: 'center', justifyContent: 'center', zIndex: 50 }} onClick={onClose}>
      <div style={{ width: 640, maxHeight: '88vh', display: 'flex', flexDirection: 'column', background: 'var(--panel)', borderRadius: 8, overflow: 'hidden', boxShadow: '0 18px 50px rgba(16,24,40,.22)' }}
        onClick={(e) => e.stopPropagation()}>
        <div style={{ flexShrink: 0, padding: '16px 20px 13px', borderBottom: '1px solid var(--line)' }}>
          <div style={{ fontSize: 15, fontWeight: 600 }}>上传文件</div>
          <div className="hint" style={{ marginTop: 3 }}>{afterSubmit}</div>
        </div>

        <form onSubmit={submit} className="sc" style={{ flexGrow: 1, minHeight: 0, padding: '16px 20px 8px' }}>
          <div
            style={{ border: '1.5px dashed var(--line-strong)', borderRadius: 6, padding: file ? '12px 14px' : '22px 14px', textAlign: 'center', cursor: 'pointer', background: 'var(--bg-soft)', marginBottom: 16 }}
            onClick={() => fileRef.current?.click()}
          >
            <input ref={fileRef} type="file" hidden multiple accept=".pdf,.docx,.docm,.dotx,.xlsx,.xlsm,.pptx,.pptm,.txt,.md"
              onChange={(e) => {
                const picked = Array.from(e.target.files ?? []).slice(0, MAX_FILES);
                if (picked.length) { setFiles(picked); setTitle(baseName(picked[0].name)); }
                e.target.value = '';
              }} />
            {files.length > 1
              ? <div style={{ fontSize: 12.5, fontWeight: 500 }}>已选 {files.length} 份　<span className="hint">共 {(files.reduce((n, f) => n + f.size, 0) / 1048576).toFixed(1)} MB · 放进同样的资料库、用同样的密级 · 点击更换</span>
                  <div className="hint" style={{ marginTop: 4, fontWeight: 400 }}>{files.slice(0, 4).map((f) => f.name).join('、')}{files.length > 4 ? ' 等' : ''}</div></div>
              : file
              ? <div style={{ fontSize: 12.5, fontWeight: 500 }}>{file.name}　<span className="hint">{(file.size / 1048576).toFixed(1)} MB · 点击更换</span></div>
              : <div style={{ fontSize: 12.5, color: 'var(--ink-2)' }}>点击选择文件（PDF / DOCX / XLSX / PPTX / TXT），一次最多 {MAX_FILES} 份</div>}
          </div>

          <div style={{ display: 'flex', gap: 12, marginBottom: 14 }}>
            <div style={{ flex: '1 1 0', minWidth: 0 }}>
              <div style={fl}>放进哪些资料库{req}<span className="hint">（可多选，一份文件只审一次、只解析一次）</span></div>
              <KbMultiSelect options={kbChoices} value={kbIds} onChange={setKbPick} placeholder="请选择" />
            </div>
            <div style={{ width: 150 }}>
              <div style={fl}>密级{req}</div>
              <select style={fi} value={classification} onChange={(e) => setLevelPick(e.target.value)}>
                {!classification && <option value="">请选择</option>}
                {levels.map(([v, label]) => <option key={v} value={v}>{label}</option>)}
              </select>
            </div>
          </div>

          {files.length <= 1 && (
            <div style={{ marginBottom: 14 }}>
              <div style={fl}>标题<span className="hint">（可不填，不填就用文件名）</span></div>
              <input style={fi} value={title} onChange={(e) => setTitle(e.target.value)} placeholder="默认用文件名" />
            </div>
          )}

          {error && <div style={{ marginBottom: 12 }}><ErrorBox message={error} /></div>}
        </form>

        <div style={{ flexShrink: 0, display: 'flex', alignItems: 'center', gap: 8, padding: '13px 20px', borderTop: '1px solid var(--line)', background: 'var(--bg-soft)' }}>
          <span className="hint">{footHint}</span>
          <div style={{ flexGrow: 1 }} />
          <button type="button" className="gbtn" onClick={onClose}>取消</button>
          <button type="button" className="pbtn" style={{ height: 28, padding: '0 13px' }} disabled={!ready || busy} onClick={(e) => void submit(e as unknown as React.FormEvent)}>
            {busy ? '上传中…' : staff ? (files.length > 1 ? `提交 ${files.length} 份审核` : '提交审核') : (files.length > 1 ? `上传 ${files.length} 份` : '上传')}
          </button>
        </div>
      </div>
    </div>
  );
}
