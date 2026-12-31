"""PPT 模板库：来源和许可的检查（PptPagesTests.cs）、上传、导入、停用、重新分析、删除、缩略图。沙箱和 office 是假的。"""
import base64
import json
import uuid
from pathlib import Path

import httpx
import pytest

from app.core import db as core_db
from app.modules.documents.storage import get_storage
from app.modules.ppt_templates import service, worker
from app.modules.ppt_templates.models import PptTemplate
from app.tools import ppt, services

REPO = Path(__file__).resolve().parents[3]


@pytest.fixture()
def lab(app, monkeypatch, tmp_path):
    """假的沙箱和 office：改 ``types`` / ``pages`` / ``sandbox_up`` / ``office_up`` 换它们回什么。"""
    from app.core.config import settings

    monkeypatch.setattr(settings, "files_root", str(tmp_path / "files"))

    class Lab:
        types = ["cover", "list", "items", "end"]
        pages = 3
        sandbox_up = office_up = True
        error = None
        runs: list = []

        def __call__(self, req):
            up = self.sandbox_up if req.url.host == "sandbox" else self.office_up
            if not up:
                raise httpx.ConnectError("没起来")
            if req.url.host == "office":
                assert req.url.path == "/render"
                return httpx.Response(200, json={"pages": [base64.b64encode(b"jpg%d" % i).decode() for i in range(self.pages)], "total": self.pages})
            code = json.loads(req.content)["code"]
            self.runs.append(code)
            if ".sample(" in code:
                return httpx.Response(200, json={"stdout": "", "error": self.error, "files": [
                    {"name": "sample.pptx", "data": base64.b64encode(b"PKsample").decode()}]})
            return httpx.Response(200, json={"stdout": json.dumps({"slides": 12, "types": self.types, "pages": []}), "error": self.error})
    fake = Lab()
    fake.runs = []
    services.http_transport = httpx.MockTransport(fake)
    yield fake
    services.http_transport = None


@pytest.fixture()
def folder(tmp_path, set_config):
    d = tmp_path / "tpl"
    (d / "previews").mkdir(parents=True)
    for n in ("blue", "red"):
        (d / f"{n}.pptx").write_bytes(b"PK" + n.encode())
    (d / "previews" / "blue.png").write_bytes(b"\x89PNG")
    (d / "templates.json").write_text(json.dumps({"templates": [
        {"id": "blue", "name": "蓝色图标", "tags": ["商务"], "file": "blue.pptx", "preview": "previews/blue.png", "slides": 39,
         "license": "CC BY 4.0", "credit": "by X", "source": "https://www.slidescarnival.com/"},
        {"id": "red", "name": "红", "file": "../red.pptx", "license": "CC0"}]}), encoding="utf-8")
    set_config("ppt.template_dir", str(d))
    return d


@pytest.fixture()
def admin(auth_client):
    return auth_client(permissions=["template.manage", "qa.internal"])


def _upload(c, data=b"PKmine", filename="公司.pptx", **over):
    form = {"name": "公司模板", "tags": "商务，简约,a,b,c", "source": "公司自有", "license": "公司自有", "credit": "", **over}
    return c.post("/api/ppt-templates/admin/upload", files={"file": (filename, data)}, data=form)


def _import():
    with core_db.session_scope() as s:
        return service.import_built_in(s)


def test_blocked_sources():
    b = service.DEFAULT_BLOCKED
    assert service.blocked("https://slidesgo.com/theme/abc", b) == "slidesgo.com"
    assert service.blocked("https://www.slidescarnival.com/template/x/1", b) is None and service.blocked("公司自有", b) is None
    assert service.blocked("http://Example.org/a", "foo.com， example.org") == "example.org"


def test_admin_needs_permission(auth_client, lab):
    c = auth_client(permissions=["qa.internal"])
    assert c.get("/api/ppt-templates/admin").status_code == 403 and _upload(c).status_code == 403
    assert c.post("/api/ppt-templates/admin/import").status_code == 403


def test_upload_checks(admin, lab, set_config):
    def code(**kw):
        r = _upload(admin, **kw)
        assert r.status_code == 400, r.text
        return r.json()["code"]
    assert code(data=b"") == "NO_FILE" and code(filename="a.potx") == "BAD_TYPE"
    assert code(name=" ") == "NO_NAME" and code(source=" ") == "NO_SOURCE"
    assert code(license="仅个人使用") == "BAD_LICENSE" and code(license="CC BY 4.0") == "NO_CREDIT"
    assert code(source="https://slidesgo.com/x") == "BLOCKED_SOURCE"
    set_config("ppt.blocked_sources", "evil.com")
    assert code(source="https://evil.com/x") == "BLOCKED_SOURCE"
    assert lab.runs == [] and admin.get("/api/ppt-templates/admin").json()["items"] == []


def test_upload_patch_preview_delete(admin, lab, audit_rows):
    r = _upload(admin).json()
    assert r["status"] == "ready" and r["problem"] is None and r["slides"] == 12 and r["types"] == ["封面", "要点", "几栏", "结尾"]
    data = admin.get("/api/ppt-templates/admin").json()
    item, = data["items"]
    assert item["tags"] == ["商务", "简约", "a", "b"] and item["types"] == ["cover", "list", "items", "end"] and item["previews"] == 3
    assert not item["builtIn"] and item["credit"] is None and item["size"] == 6 and data["licenses"][-1] == "公司自有"
    pic = admin.get(f"/api/ppt-templates/{r['id']}/preview/2")
    assert pic.content == b"jpg1" and pic.headers["content-type"] == "image/jpeg" and "private" in pic.headers["cache-control"]
    for n in (0, 4):
        assert admin.get(f"/api/ppt-templates/{r['id']}/preview/{n}").status_code == 404
    p = admin.patch(f"/api/ppt-templates/admin/{r['id']}", json={"enabled": False, "name": " 新名 ", "tags": ["深色", " "]}).json()
    assert p == {"id": r["id"], "enabled": False, "name": "新名", "tags": ["深色"]}
    # 重新分析：页数变少，多出来的旧缩略图删掉
    lab.pages = 1
    assert admin.post(f"/api/ppt-templates/admin/{r['id']}/reanalyze", json={}).json()["status"] == "ready"
    storage = get_storage()
    tid = uuid.UUID(r["id"])
    assert storage.exists(service.preview_key(tid, 1)) and not storage.exists(service.preview_key(tid, 2))
    assert admin.delete(f"/api/ppt-templates/admin/{r['id']}").status_code == 204
    assert [f for f in storage.root.rglob("*") if f.is_file()] == []
    assert admin.delete(f"/api/ppt-templates/admin/{r['id']}").status_code == 404
    assert [a.result for a in audit_rows("ppt.template.upload")] == ["Success"] and len(audit_rows("ppt.template.delete")) == 1


def test_unusable_uploads_are_kept_and_explained(admin, lab):
    lab.types = ["list"]
    assert "太少" in _upload(admin).json()["problem"]
    lab.types, lab.office_up = ["cover", "list", "end"], False
    assert "office" in _upload(admin).json()["problem"]
    lab.office_up, lab.error = True, "Traceback: 坏文件"
    assert _upload(admin).json()["problem"].startswith("分析不了")
    lab.error, lab.sandbox_up = None, False
    r = _upload(admin).json()
    assert r["status"] == "failed" and r["problem"] == "沙箱（代码解释器）连不上"
    lab.sandbox_up = True
    assert admin.post(f"/api/ppt-templates/admin/{r['id']}/reanalyze").json()["status"] == "ready"


def test_import_built_ins(admin, lab, folder, db):
    assert admin.get("/api/ppt-templates/admin").json()["builtInMissing"] == 2
    assert _import() == (6, 0)
    data = admin.get("/api/ppt-templates/admin").json()
    assert [t["name"] for t in data["items"]] == ["自由设计", "RTQEN 靛蓝", "深海蓝", "石墨橙", "红", "蓝色图标"]
    assert (data["builtInTotal"], data["builtInMissing"]) == (2, 0)
    assert {t["id"] for t in data["items"]} == {t.id for t in ppt.templates(db)}       # 和 make_ppt 认的编号一样
    n = len(lab.runs)
    assert _import() == (0, 0) and len(lab.runs) == n                                    # 都好了就不重做
    design, blue = data["items"][0], data["items"][-1]
    assert admin.delete(f"/api/ppt-templates/admin/{blue['id']}").json()["code"] == "BUILT_IN"
    assert admin.post(f"/api/ppt-templates/admin/{design['id']}/reanalyze").json()["slides"] == 6
    assert ".sample(" in lab.runs[-1]
    # 停用的导入后还是停用
    admin.patch(f"/api/ppt-templates/admin/{blue['id']}", json={"enabled": False})
    get_storage().delete(service.preview_key(uuid.UUID(blue["id"]), 1))
    assert _import() == (1, 0)
    assert admin.get("/api/ppt-templates/admin").json()["items"][-1]["enabled"] is False


def test_import_stops_when_sandbox_is_down_and_resumes(admin, lab, folder):
    lab.sandbox_up = False
    assert _import() == (0, 6)
    assert len(admin.get("/api/ppt-templates/admin").json()["items"]) == 1
    lab.sandbox_up = True
    assert _import() == (6, 0)


def test_list_for_staff(admin, lab, folder, set_config, auth_client, db):
    assert admin.get("/api/ppt-templates").json() == []                 # 后台没开 PPT
    set_config("assistant.file.pptx", "on")
    rows = admin.get("/api/ppt-templates").json()                       # 还没导入：自带的已经能用，封面先用目录里的
    assert [r["name"] for r in rows] == ["自由设计", "RTQEN 靛蓝", "深海蓝", "石墨橙", "红", "蓝色图标"]
    blue = rows[-1]
    assert (blue["slides"], blue["previews"], blue["license"]) == (39, 1, "CC BY 4.0")
    assert admin.get(f"/api/ppt-templates/{blue['id']}/preview/1").headers["content-type"] == "image/png"
    assert auth_client(role="customer", kind="Customer").get("/api/ppt-templates").json() == []
    _import()
    admin.patch(f"/api/ppt-templates/admin/{blue['id']}", json={"enabled": False})
    assert "蓝色图标" not in [r["name"] for r in admin.get("/api/ppt-templates").json()]


def test_templates_for_make_ppt(admin, lab, folder, db):
    """给 make_ppt 的清单：带上上传的（文件路径读得到），去掉停用的和用不了的。"""
    up = _upload(admin, license="CC BY 4.0", credit="by me", source="https://a.org").json()
    lab.types = []
    _upload(admin, name="用不了的")
    found = {t.name: t for t in service.templates_for_make_ppt(db)}
    assert "用不了的" not in found
    mine = found["公司模板"]
    assert (mine.id, mine.kind, mine.credit) == (up["id"], "file", "by me") and Path(mine.path).read_bytes() == b"PKmine"
    assert found["深海蓝"].theme == "navy" and found["自由设计"].kind == "design"
    admin.patch(f"/api/ppt-templates/admin/{up['id']}", json={"enabled": False})
    db.expire_all()
    assert "公司模板" not in {t.name for t in service.templates_for_make_ppt(db)}


def test_repair_uploaded_previews(admin, lab, db):
    r = _upload(admin).json()
    key = service.preview_key(uuid.UUID(r["id"]), 1)
    get_storage().delete(key)
    lab.sandbox_up = False
    assert service.repair_uploaded(db) == 0
    db.expire_all()
    assert db.get(PptTemplate, uuid.UUID(r["id"])).status == "ready"      # 只是这会儿连不上，不标成用不了
    lab.sandbox_up = True
    assert service.repair_uploaded(db) == 1 and get_storage().exists(key)


def test_import_button_answers_at_once(admin, monkeypatch):
    called = []
    monkeypatch.setattr(worker, "import_now", lambda: called.append(1))
    r = admin.post("/api/ppt-templates/admin/import", json={})
    assert r.status_code == 202 and r.json() == {"started": True} and called == [1]


def test_bundled_templates_are_listed():
    """仓库里带的 30 套：清单完整，许可都在允许的范围里。模板文件本身不进 git，在的话要对得上。"""
    d = REPO / "deploy" / "ppt-templates"
    rows = json.loads((d / "templates.json").read_text(encoding="utf-8"))["templates"]
    assert len(rows) == 30 and len({r["id"] for r in rows}) == 30
    assert all(r["license"] in service.LICENSES and r["credit"] for r in rows)
    here = {f.name for f in d.glob("*.pptx")}
    assert not here or here == {r["file"] for r in rows}
