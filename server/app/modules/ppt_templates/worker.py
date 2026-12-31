"""启动后把系统自带的 PPT 模板导进模板库（老系统 PptTemplateImportWorker）。

等一分半再开始；沙箱、office 容器还没起来就过几分钟再试，最多试 6 次。后台「PPT 模板」里也能手动点「导入自带模板」。
"""
from __future__ import annotations

import logging
import threading

from app.core.db import session_scope
from app.modules.ppt_templates import service

log = logging.getLogger("rtqen.ppt_templates")

FIRST_WAIT = 90.0
RETRY_WAIT = 300.0
ATTEMPTS = 6

_stop: threading.Event | None = None


def _run(stop: threading.Event) -> None:
    if stop.wait(FIRST_WAIT):
        return
    for attempt in range(ATTEMPTS):
        try:
            with session_scope() as db:
                if attempt == 0 and (n := service.repair_uploaded(db)):
                    log.info("重新生成了 %s 套上传模板的缩略图", n)
                added, failed = service.import_built_in(db)
            if added:
                log.info("导入了 %s 套自带 PPT 模板", added)
            if failed == 0:
                return
            log.warning("%s 套自带 PPT 模板没导入成功（沙箱或 office 容器没起来？），过几分钟再试", failed)
        except Exception:  # noqa: BLE001 后台的活，出错记下来，下次再试
            log.exception("导入自带 PPT 模板出错")
        if stop.wait(RETRY_WAIT):
            return


def start() -> None:
    global _stop
    stop()
    _stop = threading.Event()
    threading.Thread(target=_run, args=(_stop,), name="ppt-template-import", daemon=True).start()


def stop() -> None:
    if _stop is not None:
        _stop.set()


def import_now() -> None:
    """管理员点了「导入自带模板」：在后台慢慢做（每套要分析、转缩略图，30 套几分钟），列表里看进度。"""
    def work() -> None:
        try:
            with session_scope() as db:
                service.import_built_in(db)
        except Exception:  # noqa: BLE001
            log.exception("导入自带 PPT 模板出错")

    threading.Thread(target=work, name="ppt-template-import-now", daemon=True).start()
