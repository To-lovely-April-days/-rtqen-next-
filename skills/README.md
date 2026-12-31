# 技能（goose 的技能）

这里是系统自带的技能，和每条对话都要守的规矩。

| 路径 | 是什么 |
|---|---|
| `<代号>/SKILL.md` | 一个技能。43 个，从老系统 `HT.Agent.Infrastructure/Skills/*.md` 转来的 |
| `_system/规矩.md` | 每条对话都要守的规矩（老系统写在系统提示词里的那些） |
| `tools/convert.py` | 转换用的小程序：换格式、换工具名、出对照表 |
| `工具对照表.md` | 老工具名现在叫什么、搬过来没有、哪些技能用到了还没搬的工具（程序生成的，不要手改） |

## 格式

goose 认的是 Agent Skills 的 `SKILL.md`：开头 `---` 之间只认 `name`（小写字母、数字、连字符，和文件夹同名）和 `description`
（模型只凭这一句决定要不要加载）。我们自己的字段放在 `metadata` 下面：

```
---
name: quotation
description: "客户询价、要估设备的材料成本、或问报价口径、交期时用。"
metadata:
  title: "报价答复与成本估算"     # 中文名
  category: "售前与客户"
  status: enabled                # enabled / review / draft
  source: own                    # own / adapted / library
  menu: hidden                   # 可不写；hidden = 不进聊天「＋ → 技能」清单，助手照样会用
---

# 报价答复与成本估算
……
```

正文里的工具名是 goose 里的名字：我们自己的工具叫 `steward__<名字>`，加载别的技能用 `load_skill`。

## 怎么生效

1. 管家后端启动时读这里的技能放进库（`assistant_skill`）：没有的加上；有、但没人在后台改过的，内容变了就换成新的（留一版）；有人改过的不动。
2. 后台「技能」页管内容、状态（草稿 / 待审核 / 已启用）、给哪些角色用；前台「技能库」里每个人可以卸载自己不要的。
3. 每一问交给 goose 之前，后端把这个人现在能用的技能写进这条对话的工作文件夹（`.agents/skills/`），规矩写进 `.goosehints`。
   goose 每一问都重新读，所以改了马上生效；别人能用、他不能用的技能，他的 goose 里根本没有。

细节和验证过程见 `server/app/goose/README.md`。

## 重新转一遍

```bash
python3 skills/tools/convert.py            # 老系统在 ../htagentpt 时不用给参数
python3 skills/tools/convert.py --check    # 只检查
```

后端加了新工具以后重跑一遍，`工具对照表.md` 里「搬过来没有」那一列就是最新的。注意：重跑会盖掉这里手改过的 `SKILL.md`。
