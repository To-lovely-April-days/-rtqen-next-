// 系统设置 · 思考档位：每一档的思考强度，默认档位，员工能不能自己选，模型服务的上下文长度。
// 档位跟着模型走：Muse Glimmer 自带 low / medium / high / xhigh 四档，这里就是四档，强度由模型定、不能改；
// Qwen 这类是三档，每档用哪个强度在这里选。查几轮、回答多长、温度由 goose 和模型服务自己定，这里没有。
import { useQuery } from '@tanstack/react-query';
import { get } from '../../lib/api';
import { Icon } from '../../components/Icons';
import { SetCard, SetRow, SetSwitch } from './SetKit';

type Code = 'fast' | 'standard' | 'deep' | 'max';
const LEVELS: { code: Code; name: string }[] = [
  { code: 'fast', name: '快速' }, { code: 'standard', name: '标准' }, { code: 'deep', name: '深度' },
];
const MODEL_EFFORT: Record<string, string> = { low: '低', medium: '中', high: '高', xhigh: '最高' };
const EFFORTS: [string, string][] = [['off', '不思考'], ['low', '低'], ['medium', '中'], ['xhigh', '最高']];
const DEFAULTS: Record<string, string> = {
  'assistant.level.default': 'max', 'assistant.level.user_choice': 'true', 'model.chat.context_tokens': '0',
  'assistant.level.fast.effort': 'off', 'assistant.level.standard.effort': 'medium', 'assistant.level.deep.effort': 'xhigh',
};
const DEEP_MIN = 32768;

export function LevelsCard({ values, busy, onChange, onFlip }: {
  values: Record<string, string>; busy: boolean;
  onChange: (key: string, value: string) => void; onFlip: (key: string, value: string) => void;
}) {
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

  return (
    <SetCard title="思考档位" note={modelLevels ? '每一档想多深由现在的模型定，不能改' : '答得快一点，还是想得细一点'}>
      {rows.map((l) => (
        <SetRow key={l.code} name={l.name}
          desc={(l.code === 'deep' || l.code === 'max') && !deepOk && context > 0 ? <span className="set-warn">上下文不够长，这一档现在选不了</span> : undefined}>
          {modelLevels ? <span className="set-val">思考强度：{MODEL_EFFORT[l.effort] ?? l.effort}</span> : (
            <select className="inp set-in" value={v(`assistant.level.${l.code}.effort`)} aria-label={`${l.name}档思考强度`}
              onChange={(e) => onChange(`assistant.level.${l.code}.effort`, e.target.value)}>
              {EFFORTS.map(([c, t]) => <option key={c} value={c}>{t}</option>)}
            </select>
          )}
        </SetRow>
      ))}
      <SetRow name="默认用哪一档" desc="员工没选的时候用它">
        {/* 存的是「极深」而现在的模型没有这一档：系统实际按深度答，这里也显示深度 */}
        <select className="inp set-in" aria-label="默认用哪一档"
          value={v('assistant.level.default') === 'max' && !rows.some((l) => l.code === 'max') ? 'deep' : v('assistant.level.default')}
          onChange={(e) => onChange('assistant.level.default', e.target.value)}>
          <option value="auto">自动</option>
          {rows.map((l) => <option key={l.code} value={l.code}>{l.name}</option>)}
        </select>
      </SetRow>
      <SetRow name="员工可以自己选档位" desc="关掉以后，所有人都用默认那一档">
        <SetSwitch label="员工可以自己选档位" on={userChoice} disabled={busy} onFlip={(on) => onFlip('assistant.level.user_choice', on ? 'true' : 'false')} />
      </SetRow>
      <SetRow name="模型的上下文长度"
        desc={`只用来判断「深度」能不能选。填 0 就按部署时设的算${live.data ? `，现在是 ${live.data.contextTokens.toLocaleString()}` : ''}`}>
        <input className="inp set-in num" inputMode="numeric" value={v('model.chat.context_tokens')} aria-label="模型的上下文长度"
          onChange={(e) => onChange('model.chat.context_tokens', e.target.value.trim())} />
      </SetRow>
      {!deepOk && context > 0 && (
        <div className="lv-warn">
          <Icon name="warn" size={14} stroke={2} />
          <div><b>上下文现在是 {context.toLocaleString()}，深度档放不下</b>
            <span>资料、历史对话、思考和回答都要装进去。先在模型服务和部署文件里把上下文开到 32768，再把上面改成一样的数（或填 0），深度档就能选了。</span></div>
        </div>
      )}
    </SetCard>
  );
}
