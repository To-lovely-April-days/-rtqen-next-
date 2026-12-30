"""给 goose 用的工具（MCP 服务，挂在后端的 /mcp 下）。

- ``server.py``   ``mount(app)``：把 MCP 服务挂进 FastAPI；每次调用先认人、再按这个人的权限办事
- ``base.py``     工具怎么登记、一次调用拿到什么（ToolContext）、交回什么（ToolOutcome）
- ``registry.py`` 每条对话一份的引用编号表（[n] 在一条对话里不变）
- ``access.py``   这个人能查哪些资料库、哪些文件（资料那块写好后换掉默认实现）
- ``unitcalc.py`` 四则运算和单位换算
- ``chem.py``     化学式、SMILES、配平、物料衡算、反应热分级
- ``blocks.py``   卡片（组件、表格）的核对
- ``outbound.py`` 出外网的规矩：只连公网、搜索词隐去内部信息、搜索、读网页
- ``kb_tools.py`` / ``calc_tools.py`` / ``web_tools.py`` / ``card_tools.py``  各个工具
"""
