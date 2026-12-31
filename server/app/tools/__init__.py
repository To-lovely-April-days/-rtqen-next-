"""给 goose 用的工具（MCP 服务，挂在后端的 /mcp 下）。

几条通用的规矩（都在 ``server._call_sync`` 和 ``base.py`` 里）：
- 用户这一问在「＋」菜单里关掉的工具（联网搜索、内置浏览器……）这一问不给用（``base.turned_off``）；
- 工具把问题交给用户以后（ask_user、浏览器点提交前的确认），这一轮里别的工具调用都不做；
- 往外面的服务发请求之前先把数据库连接还回池里（``base.release_db``），等的时候不占着。

- ``server.py``   ``mount(app)``：把 MCP 服务挂进 FastAPI；每次调用先认人、再按这个人的权限办事
- ``base.py``     工具怎么登记、一次调用拿到什么（ToolContext）、交回什么（ToolOutcome）
- ``registry.py`` 每条对话一份的引用编号表（[n] 在一条对话里不变）
- ``access.py``   这个人能查哪些资料库、哪些文件（资料那块写好后换掉默认实现）
- ``unitcalc.py`` 四则运算和单位换算
- ``chem.py``     化学式、SMILES、配平、物料衡算、反应热分级
- ``blocks.py``   卡片（组件、表格）的核对
- ``outbound.py`` 出外网的规矩：只连公网、搜索词隐去内部信息、搜索、读网页
- ``kb_tools.py`` / ``calc_tools.py`` / ``web_tools.py`` / ``card_tools.py``  第一批工具：查资料、计算、联网、卡片

第二批（照老系统 AssistantService 搬的）：
- ``services.py``  调内网里干活的服务：代码解释器、文件检查和转图、公司模型、图像服务、DWSIM、内置浏览器
- ``files.py``     和对话附件那块打交道：读用户传的文件、把做好的文件检查过再交给用户
- ``made.py``      做文件、跑代码的规矩（哪种文件、基本检查、不原地打转、跑出错先自己改）
- ``live.py``      工具干活的中途给界面发事件（做 PPT 画好一页送一页）
- ``python_tools.py``   运行代码（run_python）：计算、出图、做文件、三维模型和外形图
- ``ppt.py`` / ``ppt_tools.py``   做 PPT（make_ppt）
- ``mesh.py``      三维模型（STEP）转成网页上能看的网格
- ``image_tools.py``    看图、识别文字、画图改图（view_image / ocr_image / make_image）
- ``sim.py`` / ``sim_tools.py``   流程模拟（process_sim，DWSIM）
- ``browser_rules.py`` / ``browser_tools.py``   内置浏览器（browser_open / read / look / act）
- ``hazard.py`` / ``lookups.py`` / ``chem_tools.py`` / ``lit_tools.py``   国家目录、PubChem、论文专利
- ``doccompare.py`` / ``translation.py`` / ``attach_tools.py``   看附件、两份文件逐条对照、整份翻译
- ``ask_tools.py``      请用户确认、询价缺项单、记住 / 删记忆、记下纠正
- ``biz_tools.py``      查价格、材料成本估算、查项目、看取值
- ``router.py``    给界面的接口：内置浏览器的面板（/api/browser/…：画面、标签、停下、下载放进附件）、PPT 模板清单（/api/ppt-templates，只读）
- ``data/``        国家目录的三份数据、三维网格转换的代码、画 PPT 给模型的规则
"""
