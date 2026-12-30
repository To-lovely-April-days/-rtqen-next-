"""组织这块：部门树、职位、自己注册和审批、审批收件箱、个人中心、头像、操作记录查询、系统设置、组织架构导入和钉钉同步。

别的块要用的（都从 ``app.modules.org.service`` 引）：
- ``scope_of(db, me)`` → ``ApprovalScope``：我能审谁交的东西（``scope.covers(user_id)``、``scope.is_approver``）
- ``is_head(db, user_id)``：是不是某个部门的主管（主管自己交的直接通过）
- ``approver_for(db, me, user_id)`` → ``ApproverInfo(auto_approve, approver_name)``
- ``request_customer(db, me, name, reason)``、``my_customer_requests(db, me)``：上传时提「新增客户」
接进来的（见 ``app.modules.org.hooks``）：文件审批由资料那块登记，客户名单由词表那块登记。
"""
