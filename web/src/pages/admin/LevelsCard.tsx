// 系统设置 · 思考档位：每一档的思考强度，默认档位，员工能不能自己选，模型服务的上下文长度。
// 档位跟着模型走：Muse Glimmer 自带 low / medium / high / xhigh 四档，这里就是四档，强度由模型定、不能改；
// Qwen 这类是三档，每档用哪个强度在这里选。查几轮、回答多长、温度由 goose 和模型服务自己定，这里没有。
import { useQuery } from '@tanstack/react-query';
import { get } from '../../lib/api';
import { Icon } from '../../components/Icons';

type Code = 'fast' | 'standard' | 'deep' | 'max';
const LEVELS: { code: Code; name: string }[] = [
  { code: 'fast', name: '快速' }, { code: 'standard', name: '标准' }, { code: 'deep', name: '深度' },
];
const MODEL_EFFORT: Record<string, string> = { low: '低 low', medium: '中 medium', high: '高 high', xhigh: '最高 xhigh' };
const EFFORTS: [string, string][] = [['off', '不思考'], ['low', '低 low'], ['medium', '中 medium'], ['xhigh', '最高 xhigh']];
const DEFAULTS: Record<string, string> = {
  'assistant.level.default': 'max', 'assistant.level.user_choice': 'true', 'model.chat.context_tokens': '0',
  'assistant.level.fast.effort': 'off', 'assistant.level.standard.effort': 'medium', 'assistant.level.deep.effort': 'xhigh',
};
const DEEP_MIN = 32768;

export function LevelsCard({ values, onChange }: { values: Record<string, string>; onChange: (key: string, value: string) => void }) {
  const v = (k: string) => values[k] ?? DEFAULTS[k] ?? '';
  const set = Number(v('model.chat.context_tokens')) || 0;
  // 系统实际按多长算：这里填了就按填的，填 0 按部署时给 goose 设的（GOOSE_CONTEXT_LIMIT）
  const live = useQuery({ queryKey: ['chat-levels'], staleTime: 60_000,
    queryFn: () => get<{ contextTokens: number; modelLevels?: boolean; options?: { code: Code; label: string; effort: string }[] }>('/api/chat/levels') });
  // 现在的模型有哪几档：服务器报上来的；报不出来（老版本）按三档
  const modelLevels = live.data?.modelLevels ?? false;
  const rows = live.data?.options?.map((o) => ({ code: o.code, name: o.label, effort: o.effort })) ?? LEVELS.map((l) => ({ ...l, effort: '' }));
  const context = live.data?.contextTokens ?? set;
  const deepOk = context >= DEEP_MIN;
  const userChoice = v('assistant.level.user_choice') !== 'false';
  const num = (k: string, w = 72) => (
    <input className="m lv-in" style={{ width: w }} inputMode="decimal" value={v(k)} onChange={(e) => onChange(k, e.target.value.trim())} aria-label={k} />
  );

  return (
    <div className="card lv-card">
      <div className="lv-hd">
        <b>思考档位</b>
        <span className="hint">员工在输入框里选「自动」或下面的某一档。{modelLevels
          ? `现在的模型自带 ${rows.length} 档思考强度，这里的 ${rows.length} 档和它们一一对应，强度由模型定，不能改。`
          : '每一档用模型的哪个思考强度在这里选。'}改完点页底「保存」，马上生效。</span>
      </div>
      <table className="lv-t">
        <thead><tr><th>档位</th><th>思考强度</th><th>状态</th></tr></thead>
        <tbody>
          {rows.map((l) => (
            <tr key={l.code}>
              <td><b>{l.name}</b></td>
              <td>
                {modelLevels ? <span className="m">{MODEL_EFFORT[l.effort] ?? l.effort}</span> : (
                  <select className="lv-in" value={v(`assistant.level.${l.code}.effort`)} onChange={(e) => onChange(`assistant.level.${l.code}.effort`, e.target.value)} aria-label={`${l.name}档思考强度`}>
                    {EFFORTS.map(([c, t]) => <option key={c} value={c}>{t}</option>)}
                  </select>
                )}
              </td>
              <td>{(l.code === 'deep' || l.code === 'max') && !deepOk ? <span className="lv-pill warn">要 32K 上下文</span> : <span className="lv-pill ok">开放</span>}</td>
            </tr>
          ))}
        </tbody>
      </table>
      <div className="lv-row">
        <label>默认档位
          {/* 存的是「极深」而现在的模型没有这一档：系统实际按深度答，这里也显示深度 */}
          <select className="lv-in" value={v('assistant.level.default') === 'max' && !rows.some((l) => l.code === 'max') ? 'deep' : v('assistant.level.default')}
            onChange={(e) => onChange('assistant.level.default', e.target.value)}>
            <option value="auto">自动</option>
            {rows.map((l) => <option key={l.code} value={l.code}>{l.name}</option>)}
          </select>
        </label>
        <button type="button" className="lv-check" aria-pressed={userChoice} onClick={() => onChange('assistant.level.user_choice', userChoice ? 'false' : 'true')}>
          <Icon name={userChoice ? 'boxOn' : 'boxOff'} size={15} />员工可以自己选
        </button>
        <label>模型服务的上下文 {num('model.chat.context_tokens', 88)} <span className="hint">token。只用来判断「深度」档能不能选；填 0 就按部署时设的算{live.data ? `（现在按 ${live.data.contextTokens.toLocaleString()} 算）` : ''}。模型真正的上下文在模型服务和部署文件里改</span></label>
      </div>
      {!deepOk && context > 0 && (
        <div className="lv-warn">
          <Icon name="warn" size={14} stroke={2} />
          <div><b>上下文现在是 {context.toLocaleString()}，深度档放不下</b>
            <span>资料、历史对话、思考和回答都要装进去。先在模型服务和部署文件里把上下文开到 32K（32768），再把这里改成一样的数（或填 0），深度档就开放；之前输入框里的「深度」是灰的。</span></div>
        </div>
      )}
    </div>
  );
}
