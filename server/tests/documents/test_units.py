"""不碰数据库的规则：谁能看、谁审谁、哪些格式读得了、原件怎么存、上传统计。多数是从老系统的测试翻过来的。"""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app.core.deps import CurrentUser
from app.modules.documents import formats, orgtree
from app.modules.documents import stats as upload_stats
from app.modules.documents.access import DocViewer, download_deny_reason, tier_scope
from app.modules.documents.orgtree import Node
from app.modules.documents.storage import FileStorage, StorageKeyError

ME, STAFF, MATE, OTHER = (uuid.uuid4() for _ in range(4))


# ── DocViewer（老系统 DriveTests）──

def test_owner_only_is_hidden_from_dept_mates():
    head = DocViewer.of(ME, [STAFF], [STAFF, MATE])   # 我是主管，管着 STAFF；MATE 是同部门同事
    assert not head.can_see("Owner", STAFF)   # 没分享的，主管也看不到
    assert head.can_see("Owner", ME)
    assert not head.can_see("Owner", MATE)
    assert head.can_see("Department", MATE)
    assert not head.can_see("Department", OTHER)
    assert head.can_see("Company", OTHER)

    staff = DocViewer.of(STAFF, [], [ME, MATE])
    assert not staff.can_see("Owner", MATE)   # 同事没分享的看不到
    assert staff.can_see("Department", MATE)


def test_shared_to_departments_includes_child_departments():
    company, tech, tech_sub, sales = (uuid.uuid4() for _ in range(4))
    nodes = [Node(company, None, None, "公司"), Node(tech, company, None, "技术部"),
             Node(tech_sub, tech, None, "研发组"), Node(sales, company, None, "销售部")]
    assert DocViewer.chain_of(tech_sub, nodes) == [tech_sub, tech, company]

    dev = DocViewer.of(OTHER, [], [], DocViewer.chain_of(tech_sub, nodes))   # 研发组的人
    assert dev.can_see("Departments", STAFF, [tech])          # 分享给技术部，研发组在它下面
    assert not dev.can_see("Departments", STAFF, [sales])
    assert dev.can_see("Departments", STAFF, [company])       # 分享给整个公司这一层
    uploader = DocViewer.of(STAFF, [], [], DocViewer.chain_of(sales, nodes))
    assert uploader.can_see("Departments", STAFF, [tech])     # 上传人自己总能看到


def test_chain_stops_on_a_cycle():
    a, b = uuid.uuid4(), uuid.uuid4()
    assert DocViewer.chain_of(a, [Node(a, b, None), Node(b, a, None)]) == [a, b]
    assert DocViewer.chain_of(None, []) == []


# ── 谁审谁（老系统 OrgTreeTests 里资料用到的）──

BOSS, PRE_HEAD, EAST_HEAD, EMP = (uuid.uuid4() for _ in range(4))
SALES, PRE, EAST, SOUTH, LONE = (uuid.uuid4() for _ in range(5))
# 销售中心(BOSS) → 售前部(PRE_HEAD) → 华东组(EAST_HEAD) / 华南组(无主管)；另有一个没主管的孤立部门
TREE = [Node(SALES, None, BOSS, "销售中心"), Node(PRE, SALES, PRE_HEAD, "售前部"), Node(EAST, PRE, EAST_HEAD, "华东组"),
        Node(SOUTH, PRE, None, "华南组"), Node(LONE, None, None, "综合部")]


def test_approver_is_the_nearest_head_up_the_tree():
    assert orgtree.approver_dept_for(TREE, EAST, EMP).id == EAST
    assert orgtree.approver_dept_for(TREE, SOUTH, EMP).id == PRE     # 华南组没主管 → 售前部主管
    assert orgtree.approver_dept_for(TREE, LONE, EMP) is None        # 一路没主管 → 交管理员
    assert orgtree.approver_dept_for(TREE, None, EMP) is None        # 没分部门


def test_a_heads_own_items_go_to_the_head_above():
    assert orgtree.is_head(TREE, EAST_HEAD)
    assert orgtree.approver_dept_for(TREE, EAST, EAST_HEAD).id == PRE


def test_scope_covers_headed_departments_and_everything_below():
    assert orgtree.scope_of(TREE, PRE_HEAD) == {PRE, EAST, SOUTH}
    assert orgtree.scope_of(TREE, EAST_HEAD) == {EAST}
    assert orgtree.scope_of(TREE, EMP) == set()


# ── 打开 / 下载被拒的原因，先后次序不能变（老系统 DownloadDenyReason）──

COMPANY = uuid.uuid4()


def _me(perms=("qa.internal",), levels=("Confidential", "Internal", "Public"), role="presales", uid=None,
        company=COMPANY):
    return CurrentUser(id=uid or uuid.uuid4(), username="u", display_name="u", role_code=role, role_id=uuid.uuid4(),
                       company_id=company, permissions=frozenset(perms), classifications=frozenset(levels))


def _doc(tier="Private", company=COMPANY, cls="Internal", review="Approved", withdrawn=False, by=None):
    kb = SimpleNamespace(tier=tier, company_id=company)
    return SimpleNamespace(is_withdrawn=withdrawn, uploaded_by_id=by or uuid.uuid4(), review=review,
                           classification=cls, kb=kb)


def test_deny_reasons_in_order():
    me = _me()
    assert download_deny_reason(me, _doc()) is None
    assert download_deny_reason(me, _doc(withdrawn=True)) == "withdrawn"
    # 下架的连上传人自己也打不开
    assert download_deny_reason(me, _doc(withdrawn=True, by=me.id)) == "withdrawn"
    assert download_deny_reason(me, _doc(review="Pending")) == "not_reviewed"
    assert download_deny_reason(me, _doc(review="Rejected")) == "not_reviewed"
    assert download_deny_reason(_me(levels=("Internal", "Public")), _doc(cls="Confidential")) == "classification_out_of_scope"
    assert download_deny_reason(me, _doc(company=uuid.uuid4())) == "company_out_of_scope"
    assert download_deny_reason(me, _doc(tier="Public", company=uuid.uuid4())) == "company_out_of_scope"
    assert download_deny_reason(me, _doc(tier="Shared", company=None)) is None      # 共享库属集团
    assert download_deny_reason(_me(role="hq_reviewer"), _doc()) == "reviewer_no_private_access"
    assert download_deny_reason(_me(role="hq_reviewer"), _doc(tier="Shared", company=None)) is None


def test_own_file_always_opens_and_manager_opens_unreviewed():
    me = _me(perms=(), levels=())   # 「只开资料夹」把权限都收了、密级也没有
    assert download_deny_reason(me, _doc(review="Pending", cls="Confidential", by=me.id)) is None
    # 自己传的、但库是别家公司的：不算「自己的」，照常往下判
    assert download_deny_reason(me, _doc(by=me.id, company=uuid.uuid4())) == "classification_out_of_scope"
    manager = _me(perms=("corpus.manage",))
    assert download_deny_reason(manager, _doc(review="Pending")) is None


def test_customer_cannot_reach_a_private_kb_even_for_public_level():
    customer = _me(perms=("qa.public", "customer.self"), levels=("Public",), role="customer")
    assert download_deny_reason(customer, _doc(cls="Public")) == "tier_out_of_scope"
    assert download_deny_reason(customer, _doc(cls="Public", tier="Shared", company=None)) == "tier_out_of_scope"
    assert download_deny_reason(customer, _doc(cls="Public", tier="Public")) is None
    assert download_deny_reason(customer, _doc(cls="Internal", tier="Public")) == "classification_out_of_scope"
    # 开着「只开资料夹」：内部问答被收掉，能交资料的照样打得开内部资料
    assert download_deny_reason(_me(perms=("corpus.upload",)), _doc()) is None


def test_tier_scope():
    assert tier_scope(_me(perms=("qa.internal", "qa.public"))) == ["Shared", "Private", "Public"]
    assert tier_scope(_me(perms=("qa.internal",), role="hq_reviewer")) == ["Shared"]
    assert tier_scope(_me(perms=("qa.public",))) == ["Public"]
    assert tier_scope(_me(perms=("corpus.upload",))) == []


# ── 哪些格式读得了（老系统 FileFormatsTests）──

@pytest.mark.parametrize(("name", "readable"), [
    ("支架.SLDPRT", False), ("总装.sldasm", False), ("流程.dwg", False), ("动画.mp4", False), ("资料.zip", False),
    ("说明书.PDF", True), ("方案.docx", True), ("老方案.doc", True), ("照片.jpg", True), ("没有扩展名", True),
])
def test_unreadable_formats_are_stored_only(name, readable):
    assert formats.can_read(name) is readable


def test_normal_heads_pass():
    assert formats.head_problem("a.pdf", b"%PDF-1.7") is None
    assert formats.head_problem("a.pdf", b"\r\n\r\n%PDF-1.4") is None
    assert formats.head_problem("a.docx", b"PK\x03\x04") is None
    assert formats.head_problem("a.png", "随便什么".encode()) is None


def test_bad_heads_say_what_to_do():
    assert "0 字节" in formats.head_problem("a.docx", b"")
    assert "密码" in formats.head_problem("a.xlsx", bytes([0xD0, 0xCF, 0x11, 0xE0, 0xA1]))
    assert "6274" in formats.head_problem("a.pdf", bytes([0x62, 0x74, 0x01]))


@pytest.mark.parametrize("name", ["a.pdf", "a.docx", "a.xlsx"])
def test_encryption_software_head_is_recognised(name):
    assert "先解密" in formats.head_problem(name, bytes([0, 0, 0x5B, 0, 0xE5, 0x8B, 0x87, 0x65, 0xF6]))


# ── 原件怎么存（老系统 FileStorageTests）──

def test_storage_save_at_overwrites_and_reads_back(tmp_path):
    storage = FileStorage(tmp_path / "s")
    key = f"ppt-templates/{uuid.uuid4().hex}/p1.jpg"
    storage.save_at(key, "旧图".encode())
    storage.save_at(key, "新图".encode())
    assert storage.exists(key)
    assert storage.read(key).decode() == "新图"


def test_storage_rejects_keys_outside_the_root(tmp_path):
    storage = FileStorage(tmp_path / "s")
    with pytest.raises(StorageKeyError):
        storage.save_at("../outside.jpg", b"\x01")
    with pytest.raises(StorageKeyError):
        storage.read("../../etc/passwd")


def test_storage_key_layout_matches_the_old_one(tmp_path):
    import io
    import re

    storage = FileStorage(tmp_path / "s")
    key, size, digest = storage.save(io.BytesIO(b"abc"), "合同/报价.pdf")
    assert re.fullmatch(r"\d{4}/\d{2}/[0-9a-f]{32}_合同_报价\.pdf", key)
    assert size == 3
    assert digest == "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
    copy = storage.copy(key, "pub_报价.pdf")
    assert copy != key and storage.read(copy) == b"abc"
    storage.delete(key)
    storage.delete(key)   # 再删一次不报错
    assert not storage.exists(key)


# ── 上传统计（老系统 UploadStatsTests）──

A, B = uuid.uuid4(), uuid.uuid4()
DAY = datetime(2026, 12, 1, tzinfo=timezone.utc)
G = upload_stats.UploadGroup
GROUPS = [
    G(A, "Approved", "Parsed", 5, 500, 1, DAY),
    G(A, "Approved", "Failed", 2, 20, 2, DAY + timedelta(days=3)),
    G(A, "Pending", "NotParsed", 1, 10, 0, DAY),
    G(B, "Approved", "StoredOnly", 7, 7000, 0, DAY),
    G(B, "Approved", "Waiting", 1, 1, 0, DAY),
    G(B, "Approved", "NotParsed", 1, 1, 0, DAY),
    G(B, "Rejected", "NotParsed", 3, 3, 0, DAY),
]


def test_states_add_up_to_the_total():
    t = upload_stats.tally(GROUPS)
    assert t.count == 20
    assert t.size == 7535
    assert t.count == t.done + t.stored + t.working + t.failed + t.pending + t.rejected
    assert (t.done, t.stored, t.working, t.failed, t.pending, t.rejected) == (5, 7, 2, 2, 1, 3)
    assert t.recent == 3
    assert t.last == DAY + timedelta(days=3)


def test_biggest_uploader_first():
    rows = upload_stats.by_user(GROUPS)
    assert [r[0] for r in rows] == [B, A]
    assert [r[1].count for r in rows] == [12, 8]


def test_no_uploads_is_all_zero():
    t = upload_stats.tally([])
    assert t.count == 0
    assert t.last is None
    assert upload_stats.by_user([]) == []
