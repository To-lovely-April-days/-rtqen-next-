"""翻译页：分段分批（Batch3Tests.cs 的 TextSegmenterTests、DocxTranslatorTests）、文字翻译、整份 Word 翻译和下载。"""
import io
import json

import httpx
import pytest
from docx import Document

from app.core import db as core_db
from app.core.db import new_id
from app.modules.terms.models import Term
from app.tools import services, translation

SEG = translation.SENTINEL


@pytest.fixture()
def model(set_config, monkeypatch, tmp_path):
    """假的公司模型。``model.answer``：收到一批段落，回译出的段落；``model.asked``：收到的（系统提示，段落）。"""
    from app.core.config import settings

    monkeypatch.setattr(settings, "files_root", str(tmp_path / "files"))
    set_config("model.chat.url", "http://model/v1")

    class Model:
        def __init__(self):
            self.asked = []
            self.answer = lambda parts: ["[EN] " + p for p in parts]

        def __call__(self, req):
            msgs = json.loads(req.content)["messages"]
            parts = msgs[1]["content"].split(f"\n{SEG}\n")
            self.asked.append((msgs[0]["content"], parts))
            return httpx.Response(200, json={"choices": [{"message": {"content": f"\n{SEG}\n".join(self.answer(parts))}}]})
    m = Model()
    services.http_transport = httpx.MockTransport(m)
    yield m
    services.http_transport = None


@pytest.fixture()
def terms(app):
    with core_db.session_scope() as s:
        for zh, en, domain, status in (("反应釜", "reactor", "设备", "Approved"), ("搅拌", "agitation", "工艺", "Approved"),
                                       ("夹套", "jacket", "设备", "Pending")):
            s.add(Term(id=new_id(), zh=zh, en=en, domain=domain, status=status))


@pytest.fixture()
def staff(auth_client):
    return auth_client(permissions=["translate"])


def _docx(*paragraphs):
    doc = Document()
    for p in paragraphs:
        doc.add_paragraph(p)
    out = io.BytesIO()
    doc.save(out)
    return out.getvalue()


# ── 分段分批 ─────────────────────────────────────────

def test_batches_stay_under_the_limit_and_lose_nothing():
    batches = translation.batch([chr(ord("a") + i) * 120 for i in range(10)], 300)
    assert all(sum(map(len, b)) <= 300 for b in batches) and sum(map(len, batches)) == 10


def test_long_paragraph_is_cut_at_sentence_ends():
    para = "这是一句用于验证边界回退的话。" * 40
    pieces = [p for b in translation.batch([para], 300) for p in b]
    assert len(pieces) >= 2 and all(p.endswith("。") for p in pieces[:-1]) and "".join(pieces) == para


def test_blank_lines_and_crlf():
    assert translation.split_paragraphs("第一段\r\n\r\n第二段\n") == ["第一段", "第二段"]


# ── 文字 ─────────────────────────────────────────────

def test_text_translation_with_terms(staff, model, terms, audit_rows):
    r = staff.post("/api/translate", json={"text": "反应釜带夹套\n\n搅拌转速 60 rpm", "direction": "zh2en", "termDomain": None, "bilingual": True})
    body = r.json()
    body["termsApplied"].sort(key=lambda t: t["en"], reverse=True)
    assert r.status_code == 200 and body == {
        "translation": "[EN] 反应釜带夹套\n[EN] 搅拌转速 60 rpm",
        "pairs": [{"source": "反应釜带夹套", "target": "[EN] 反应釜带夹套"}, {"source": "搅拌转速 60 rpm", "target": "[EN] 搅拌转速 60 rpm"}],
        "termsApplied": [{"zh": "反应釜", "en": "reactor", "domain": "设备"}, {"zh": "搅拌", "en": "agitation", "domain": "工艺"}],
        "contractNotice": None}
    assert "反应釜 => reactor" in model.asked[0][0] and "夹套" not in model.asked[0][0].split("[术语对照]")[-1]
    assert audit_rows("translate.text")[0].detail["terms"] == 2
    r = staff.post("/api/translate", json={"text": "反应釜和搅拌", "direction": "zh2en", "termDomain": "工艺"}).json()
    assert [t["zh"] for t in r["termsApplied"]] == ["搅拌"] and r["pairs"] == []


def test_mismatched_batch_does_not_shift_later_pairs(staff, model, set_config):
    set_config("translate.batch_chars", "200")
    first = ["甲" * 90, "乙" * 90]
    model.answer = lambda parts: ["merged"] if len(parts) == 2 else ["last"]
    r = staff.post("/api/translate", json={"text": "\n".join([*first, "丙" * 150]), "direction": "zh2en", "bilingual": True}).json()
    assert r["pairs"] == [{"source": "\n".join(first), "target": "merged"}, {"source": "丙" * 150, "target": "last"}]


def test_text_rules(staff, model, auth_client):
    def code(**body):
        r = staff.post("/api/translate", json=body)
        assert r.status_code == 422
        return r.json()["code"]
    assert code(text=" ", direction="zh2en") == "TRANSLATE_EMPTY"
    assert code(text="x", direction="fr") == "TRANSLATE_DIRECTION"
    r = staff.post("/api/translate", json={"text": "甲方应付款，乙方供货", "direction": "zh2en"}).json()
    assert "合同" in r["contractNotice"]

    def down(req):
        raise httpx.ConnectError("没起来")
    services.http_transport = httpx.MockTransport(down)
    assert code(text="x", direction="zh2en") == "TRANSLATE_UNAVAILABLE"
    assert auth_client(permissions=["qa.internal"]).post("/api/translate", json={"text": "x", "direction": "zh2en"}).status_code == 403


# ── 整份 Word ────────────────────────────────────────

def _send(c, data, name="方案.docx", **form):
    return c.post("/api/translate/file", files={"file": (name, data)}, data={"direction": "zh2en", **form})


def test_file_translation_and_download(staff, model, terms, set_config, auth_client, audit_rows):
    set_config("translate.batch_chars", "200")
    # 术语在第二批才出现，也要命中，而且两批用同一份对照
    r = _send(staff, _docx("甲" * 198, "反应釜到货")).json()
    assert r["outputFileName"] == "方案.en.docx" and r["report"] == {"paragraphs": 2, "translated": 2, "unfillable": []}
    assert [t["en"] for t in r["termsApplied"]] == ["reactor"] and r["contractNotice"] is None
    assert len(model.asked) == 2 and all("反应釜 => reactor" in system for system, _ in model.asked)
    got = staff.get(f"/api/translate/files/{r['taskId']}")
    assert got.status_code == 200 and "%E6%96%B9%E6%A1%88.en.docx" in got.headers["content-disposition"]
    assert Document(io.BytesIO(got.content)).paragraphs[1].text == "[EN] 反应釜到货"
    # 同公司有翻译权限的能下（校对）；没有权限的不行
    assert auth_client(permissions=["translate"]).get(f"/api/translate/files/{r['taskId']}").status_code == 200
    assert auth_client(permissions=["qa.internal"]).get(f"/api/translate/files/{r['taskId']}").status_code == 403
    assert staff.get(f"/api/translate/files/{new_id()}").json()["code"] == "TASK_NOT_FOUND"
    assert audit_rows("translate.file")[0].target_id == r["taskId"]


def test_other_company_cannot_download(staff, model, db, audit_rows):
    from app.modules.translate.models import TranslationTask

    task_id = _send(staff, _docx("一段")).json()["taskId"]
    db.query(TranslationTask).update({"company_id": new_id(), "user_id": new_id()})
    db.commit()
    assert staff.get(f"/api/translate/files/{task_id}").status_code == 403
    assert audit_rows("translate.download")[0].result == "Denied"


def test_contract_notice_goes_into_the_header(staff, model):
    doc = Document()
    doc.add_paragraph("甲方向乙方付款")
    doc.sections[0].header.paragraphs[0].text = "霍桐"
    doc.add_section()
    out = io.BytesIO()
    doc.save(out)
    r = _send(staff, out.getvalue()).json()
    assert "合同" in r["contractNotice"] and r["report"]["unfillable"] == []
    got = Document(io.BytesIO(staff.get(f"/api/translate/files/{r['taskId']}").content))
    assert [p.text for p in got.sections[0].header.paragraphs] == ["[EN] 霍桐", r["contractNotice"]]
    assert got.sections[1].header.is_linked_to_previous
    assert got.paragraphs[0].text == "[EN] 甲方向乙方付款"


def test_bad_files(staff, model):
    assert _send(staff, b"x", "a.pdf").json()["code"] == "TRANSLATE_FORMAT"
    assert _send(staff, b"not a zip").json()["code"] == "TRANSLATE_BAD_FILE"
    assert _send(staff, _docx("x"), direction="").json()["code"] == "TRANSLATE_DIRECTION"
    assert staff.post("/api/translate/file", data={"direction": "zh2en"}).json()["code"] == "NO_FILE"
