"""真走一遍启停：国家目录放进库、客户名单登记给组织那块、客户名和台账登记成出外网要隐去的词。"""
from __future__ import annotations

from fastapi.testclient import TestClient


def test_startup_loads_catalogue_and_wires_hooks(app, db):
    from app.modules.hazard.models import ControlledChemical, HazardChemical, HazardProcess
    from app.modules.org import hooks
    from app.modules.projects import service as projects
    from app.modules.vocab import service as vocab
    from app.tools import outbound

    saved = list(outbound._sensitive_providers)
    try:
        with TestClient(app):
            assert db.query(HazardProcess).count() == 18
            assert db.query(HazardChemical).count() > 2828 and db.query(ControlledChemical).count() == 112
            assert hooks.customer_dir("names") == vocab.customer_names
            assert hooks.customer_dir("add") == vocab.add_customer and hooks.customer_dir("rename") == vocab.rename_customer
            assert vocab.sensitive_terms in outbound._sensitive_providers
            assert projects.sensitive_terms in outbound._sensitive_providers
    finally:
        hooks.clear()
        outbound.clear_sensitive_terms()
        for fn in saved:
            outbound.register_sensitive_terms(fn)
