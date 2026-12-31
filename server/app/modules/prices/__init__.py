"""价格库：导入采购价格表（认列、找问题、和上一版比）、查价格、看价格历史。

看要 ``price.view``（或 ``price.manage``），导入和删除要 ``price.manage``；全部按公司隔离。
采购价是机密：没有权限的人查不到，操作记录里也不写价格数字。

别的块要用的：
- ``app.modules.prices.api.search(db, user, query, limit=20) -> list[dict]``
- ``app.modules.prices.api.estimate(db, user, items) -> dict``（合计由系统按价格库重算）
- ``app.modules.prices.sheet``：认表头、取价格的纯逻辑（``guess`` / ``extract`` / ``diff`` / ``cost_line``）
"""
