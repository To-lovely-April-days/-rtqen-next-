"""受控词表：文档类别、设备类型、客户名称、术语领域这几份「只能从里面选」的清单，带别名。

别的块要用的（都从 ``app.modules.vocab.service`` 引）：
- ``is_valid(db, key, value)``：这个取值在不在词表里（在用的才算）
- ``values(db, key, active_only=True)``：一份词表的取值
- ``VocabKeys``：``device_type`` / ``doc_category`` / ``customer_name`` / ``term_domain``

启动时（router.py 的 ``on_startup``）把客户名单登记给组织那块，把客户名登记成「不能出外网的词」。
"""
