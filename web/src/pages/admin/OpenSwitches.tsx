// 系统设置顶上两个开关：只开资料夹、允许员工自己注册。点一下就存。
import { SetCard, SetRow, SetSwitch } from './SetKit';

const ITEMS: [string, string, string][] = [
  ['app.drive_only', '只开资料夹',
    '员工登录后只看到资料夹，对话、项目、案例、价格先不开放。管理员和客户门户不受影响。'],
  ['auth.self_signup', '允许员工自己注册',
    '登录页显示「注册账号」。管理岗由系统管理员审批，其余由部门主管审批，通过后才能登录。'],
];

export default function OpenSwitches({ cfg, busy, onFlip }: { cfg: Record<string, string>; busy: boolean; onFlip: (key: string, value: string) => void }) {
  return (
    <SetCard id="st-open" title="开放给员工">
      {ITEMS.map(([key, title, desc]) => (
        <SetRow key={key} name={title} desc={desc}>
          <SetSwitch label={title} on={cfg[key] === 'on'} disabled={busy} onFlip={(on) => onFlip(key, on ? 'on' : 'off')} />
        </SetRow>
      ))}
    </SetCard>
  );
}
