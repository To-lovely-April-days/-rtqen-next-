"""谁的工具清单里有什么：没权限、没开、没装的，连清单里都不出现。"""
from __future__ import annotations

from app.core import db as core_db
from app.core.deps import build_current_user
from app.tools import base, biz_tools
from app.tools import server as _server  # noqa: F401  引进来工具就登记齐了


def _names(user) -> set[str]:
    with core_db.session_scope() as s:
        me = build_current_user(s, user.id, check_session=False)
        return {t.name for t in base.tools_for(me, s)}


SECOND_BATCH = {"run_python", "make_ppt", "process_sim", "browser_open", "browser_read", "browser_act", "browser_look", "chemical_info",
                "hazard_lookup", "search_literature", "read_attachments", "view_image", "ocr_image", "compare_documents",
                "ask_user", "inquiry_form", "note_correction"}


def test_employee_gets_the_second_batch_but_not_what_needs_permission_or_setup(make_user):
    names = _names(make_user(permissions=["qa.internal"]))
    assert SECOND_BATCH <= names
    assert not {"search_prices", "cost_estimate", "query_projects", "make_image", "translate_file"} & names      # 要权限的、要先配服务的
    assert "list_catalog" in names                                                              # 能查资料就能看文档类别


def test_permissions_and_settings_open_the_rest(make_user, set_config):
    class Prices:
        def can_view(self, user):
            return user.has("price.view")

    biz_tools.install(prices=Prices())
    set_config("assistant.image_gen_url", "http://imagegen:8003")
    names = _names(make_user(permissions=["qa.internal", "price.view", "project.search", "translate"]))
    assert {"search_prices", "cost_estimate", "query_projects", "list_catalog", "make_image", "translate_file"} <= names
    set_config("assistant.tool.run_python", "off")
    set_config("assistant.tool.browser", "off")
    set_config("assistant.tool.search_prices.roles", "purchasing")
    names = _names(make_user(permissions=["qa.internal", "price.view"]))
    assert not {"run_python", "browser_open", "browser_read", "browser_act", "search_prices", "cost_estimate"} & names
    assert "browser_look" in names                                                              # 「看画面」有自己的开关


def test_customers_only_get_the_few_display_tools(make_user):
    names = _names(make_user(role="customer", kind="Customer"))
    assert {"ask_user", "inquiry_form", "show_table", "show_block"} <= names
    assert not {"run_python", "make_ppt", "process_sim", "browser_open", "browser_look", "chemical_info", "hazard_lookup", "search_literature",
                "view_image", "ocr_image", "make_image", "compare_documents", "translate_file", "search_prices", "cost_estimate",
                "query_projects", "remember", "forget", "web_search"} & names


def test_every_tool_has_a_chinese_label_a_description_and_an_object_schema():
    for spec in base.TOOLS.values():
        assert spec.label and spec.description, spec.name
        assert spec.schema.get("type") == "object" and isinstance(spec.schema.get("properties"), dict), spec.name
        for required in spec.schema.get("required", []):
            assert required in spec.schema["properties"], (spec.name, required)
