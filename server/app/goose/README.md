# 接 goose（`app/goose`）和对话的管家层（`app/modules/chat`）

约定见 `docs/架构.md`，线上真实的样子见 `spike/goose/` 和 `server/tests/goose/fixtures/*.jsonl`（真 goose 1.64.0 接假模型录的）。

## 文件

| 文件 | 管什么 |
|---|---|
| `acp.py` | 和 `goose serve` 说话：WebSocket 上的 JSON-RPC。`AcpClient`：握手、新建会话（点名只开哪些工具）、重开会话、提问、喊停、回答「让不让用这个工具」。收到的每一条认成有类型的事件 |
| `runner.py` | 每人一份 goose。`GooseRunner` 是接口，`LocalProcessRunner` 是本机进程的实现；`get_runner()` 按 `GOOSE_RUNNER` 挑 |
| `docker_runner.py` | 每人一个容器的那种实现（`GOOSE_RUNNER=docker`，设置是 `GOOSE_DOCKER_*`），连同模型转发和挡住 goose 容器乱访问后端的 `GooseNetGate`。**只对着假的 Docker 测过** |
| `middleware.py` | 建应用时把 `GooseNetGate` 加上（只在 `docker` 时） |
| `workdir.py` | 往对话的工作文件夹里放东西（本机直接写，容器里走 Docker） |
| `translate.py` | goose 的事件 → 聊天页认的 SSE 事件；重发的历史 → 和当时存的一样形状的 payload |
| `settings.py` | 这块的环境变量（表在文件开头） |
| `../modules/chat/turns.py` | 正在答的每一轮（后台任务，不跟着网页连接走） |
| `../modules/chat/service.py` | 库操作、时间线怎么拼、别的块接进来的口子 |
| `../modules/chat/router.py` | 接口 |
| `../modules/chat/citation.py` | 回答后核对引用编号和带单位的数字（照老系统 CitationCheck） |

## 一轮回答怎么走

1. `POST /api/chat/completions`：核对有问答权限 → 找到或新建 `qa_session` → 起一个后台任务 `TurnRun`，这条 HTTP 连接只是在听它发的事件。
2. 后台任务：拿到这个人的 goose（没起就起）→ goose 会话没有就新建，`_meta.enabledExtensions` 里点名：
   我们的工具（`STEWARD_MCP_URL`，带 `Authorization: Bearer <身份令牌>`），配置了 `GOOSE_DEVELOPER_TOOLS` 才加 goose 自带的跑命令、写文件（客户账号不加）。
   已有的会话在这份 goose 里第一次用、或者令牌过了一半寿命，就 `session/load` 一次并把新令牌换进去（实测：load 时在 `mcpServers` 里给同名的 steward，goose 就用新的请求头）。
3. `session/prompt`，事件一条条转成 SSE（对照表在 `docs/架构.md`，形状在 `translate.py` 开头）。
4. 结束：发 `evidence`、`verify`、`usage`、`done {messageId}`，把这一轮存成一条 `qa_message`（payload 就是聊天页打开历史时还原用的那份）。

几种岔路：

- **停止**：聊天页是把连接断开。服务端发现没人听了 → `session/cancel` → 把做到哪存下来（`interrupted: true`），可以「接着做」。也有明确的 `POST /api/chat/stop`。
- **工具要批准**（`GOOSE_MODE=approve` 时）：goose 发 `session/request_permission` → 发 `ask`（确认卡）和 `done`，这一段结束，goose 那边挂着等。
  聊天页点了选项，会把选项上的字当下一句话发到 `completions`：对上了就回给 goose，新开一段接着收（存成新的一条 `qa_message`，问题是那个选项）；
  对不上就当不同意、那一问作罢，再把这句话当新的一问。`CHAT_ASK_MINUTES` 没人答也作罢。也有明确的 `POST /api/chat/answer`。
- **工具自己要问用户**（`ask_user`、内置浏览器点提交之前）：工具结果里带 `rtqen.ask` → 发 `ask` 和 `done`，这一段存成等回答的一轮，
  同时 `session/cancel` 让模型别再往下写。goose 那边没有东西挂着；用户点的选项（或者自己写的话）就是同一个 goose 会话里的下一问，
  模型看得到刚才的工具调用和结果。存着的那张卡记上「已回答」。
- **出错**：流已经开始了，错只能当 `error {code, message}` 事件发。`INTERNAL_ERROR` 聊天页会自己重试两次；
  `GOOSE_UNAVAILABLE`（没装、没配模型）、`MODEL_UNAVAILABLE`（连不上模型）直接照实显示。

## 历史（`GET /api/qa-sessions/{id}/timeline`）

聊天内容让 goose 重发一遍（`session/load`），转成 payload；编号、反馈、用时、token 用我们存的。
两边对不上（goose 整理过上下文、数据丢了）或 goose 这会儿用不了，就全按我们存的。中间停下来问过用户的那一问也按我们存的（确认卡和回的话 goose 那边没有）。

## 给做工具的人

工具结果的 `structuredContent` 放 `{"rtqen": {...}}`，认的键见 `translate.py` 开头：`cards`、`sources`、`result`、`label`、`detail`、`computed`、`step.status`、`events`、`ask`。

- 身份令牌里的会话编号是 **我们的对话编号**（`qa_session.id`），不是 goose 的。`service.session_for_tool(db, me)` 取这条对话。
- `turns.turn_context(对话编号)`：正在答的这一问带的设置（只查哪些库、关了哪些插件、附件……）。
- `translate.register_tool_labels({...})`：工具在「查了几步」里显示的名字。
- `chat.service.register_turn_end_listener(fn)`：`fn(对话编号)`，一轮不管怎么结束的都叫一声。
- `chat.service.register_answer_listener(fn)`：`fn(db, me, message, info)`，一轮正常答完、存回答的同一个事务里叫一声。
  `info.no_evidence`（查了资料却一条没引用）、`info.unverified`（有数字在原文里核对不上）、`info.searches`、`info.verify`。
  回答质量那块用它建老系统的 NoEvidence / Unverified 问题单。查了却没引用时，搜过的词同时记进 `qa_message.no_result_hints`。
- 工具结果的 `rtqen.searches`（可不给）：这一步搜了哪些词。不给时，名字是「……_search」的工具按参数里的 `query` 记。

追问时引前几轮的编号：每一轮开始前，`chat.service.prior_evidence` 把这条对话以前查到的依据（工具那块的编号表里的全文，
没有就用我们存的回答里的那份）交给 `Translator.seed_evidence`，所以「第一条再说说」里的 [1] 照样算引用、能点开、数字照样核对。
重开对话时，画图栏里改过的图以我们存的为准（同一个 `draft` 的卡片不用 goose 重发的原样）。
- 每一问开始前会调 `app.tools.registry.registry.begin_turn(...)`。

## 技能和规矩（第二批）

goose 怎么拿到技能和「每条对话都要守的规矩」，是读它的源码、再用 1.64.0 接假模型看它发给模型的请求验过的：

- **技能**：会话的工作文件夹（`session/new` 的 cwd，我们给的是 `<GOOSE_ROOT>/<账号>/work/<对话编号>`）下的
  `.agents/skills/<代号>/SKILL.md`。清单（代号 + description）进系统提示词，模型用 goose 自带的 `load_skill`（`name` = 代号）拿全文。
  goose **每一问都重新读**这个文件夹，所以每一问之前按这个人当下的角色、自己卸载了哪些重写一遍（`app/modules/skills/service.py` 的
  `prepare_workdir`，对话那块在 `chat.service.register_workdir_prep` 这个口子上叫它），改角色、停用技能下一问就生效。
- **工作文件夹不一定在后端这台机器上**：`GOOSE_RUNNER=docker` 时它在那个人容器的卷里（`/work/sessions/<对话编号>`）。
  所以技能和规矩不直接写磁盘，走 `app/goose/workdir.py`：本机的直接写；容器里的打成 tar 用 Docker 的 `put_archive` 送进去
  （文件主人设成容器里的 goose 用户），清理用 `exec_run`。**容器这条路只用假容器测过，没在真的 Docker 上跑过。**
  放不进去、或者规矩文件找不到，这一问就不答（页面上提示「规矩和技能没有备好」），不会让没带规矩的助手作答。
- goose 还会看 `~/.agents/skills`、`~/.claude/skills`、`<GOOSE_PATH_ROOT>/config/skills`：这几处我们不放东西。
  跑 goose 的那个系统账号的家目录里不要放技能，否则所有人都看得到。
- goose 自带两个关不掉的技能（`goose-doc-guide`、`web-search`）。同名的放在工作文件夹里会盖过它们，所以各放了一个「本平台不用」的空壳。
- **规矩**：工作文件夹里的 `.goosehints`（`AGENTS.md` 也认）进系统提示词的「Project Hints」一段，也是每一问重新读。
  内容是仓库根 `skills/_system/规矩.md` 填上公司名、提问人、后台配的公司简介和公司规则。
  goose 自己那段开场白（「You are … goose」）还在前面，去不掉；规矩里写了被问到是谁时怎么答。
- 「每个工具都问」的模式（`GOOSE_MODE=approve`）下，加载技能不去问用户，直接放行（它只是让模型看一份指南）。
- 系统自带的技能在仓库根 `skills/<代号>/SKILL.md`（43 个，`skills/tools/convert.py` 从老系统转来的），启动时进库
  （`assistant_skill`）；后台「技能」页改的以库里为准。镜像里装在 `/app/skills`；位置不在仓库根时配 `SKILLS_DIR`。

## 后台自己问模型（`app/modules/lit_tasks/oneshot.py`）

首页问候、学术速览、文献任务这些用这个人自己的 goose 开一个不带工具的临时会话，`session/new` 的 `_meta` 里带 `hidden: true`。
1.64.0 实测：goose 把它记成 `hidden` 类型，不进 `session/list`；给的不是布尔值会报「hidden must be a boolean」；照样能问答，也照样会多问一次模型起标题。

## 思考档位

`POST /api/chat/completions` 的 `level`（auto / fast / standard / deep / max）照老规矩定出这一问用哪一档（`chat/levels.py`），
发 `level {level, auto, reason, effort, applied}`，思考那一行的说明带上档位。

goose 这边能调的只有会话的「思考强度」：`session/new` 回信的 `configOptions` 里有一项 `thinking_effort`
（category 是 `thought_level`），用 `session/set_config_option {sessionId, configId, value}` 改。能选哪些值看模型：
实测假模型（goose 不认识的模型名）只有 `off` 一个值，这时设别的值 goose 原样不动、也不报错。所以只有这个模型报了不止一个值才设，
设完再看一眼是不是真改了；没设上 `applied` 是 false。老系统每档的「最多查几轮」「回答最长」「温度」goose 没有按会话调的地方，现在不起作用。

## 工具引出来的界面事件、进度、边跑边出的输出

- 工具结果的 `rtqen.events` 认的种类和形状见 `translate.py` 开头和 `tool_event`；plan / agents / wrap / unfinished 同时记进存下来的那份。
- 工具中途报的进度（MCP 的 progress）放进这一步的说明：「高压釜 密封（正在查第 2 个资料库）」。
- goose 自带的跑命令边跑边出的输出：最新的一行放进说明（「make build（输出：编译第 2 个文件）」），做完说明回到原样，
  整段输出的末尾存在这一步的 `output` 里。聊天页的步骤只有「名字 / 说明 / 结果」三格，没有地方滚动显示整段输出。

## 测试

`tests/goose/`：`test_translate.py` 用录下来的帧；标了 `goose` 的起假模型（`fake_model.py`）、假工具（`fake_steward.py`）、真的 goose、真的后端。
`tests/chat/`：不起 goose，用照着录的帧演的假 goose（`conftest.py` 的 `ScriptedAcp`）。

重录帧：照 `tests/goose/test_runner.py` 的样子起一份 goose，`AcpClient(url, on_frame=...)` 把每条来回写成 `{"dir": "in"|"out", ...}` 一行一条。
