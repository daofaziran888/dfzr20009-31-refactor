"""跨模块联动事件的可靠投递。

撤回经费时不直接在请求线程里硬联动，而是登记 outbox 事件，由本模块按
注册的处理器投递。即使首次联动失败或回复丢失，重放待处理事件即可继续
把这笔停止办完；已完成的事件带结果幂等返回，重放不会重复生效。
"""
from __future__ import annotations

from typing import Any, Callable

from app.store import OUTBOX_DONE, OUTBOX_PENDING, store

# 处理器签名：(event) -> (结果字典, 错误信息或 None)。
Handler = Callable[[dict[str, Any]], tuple[dict[str, Any], str | None]]
_HANDLERS: dict[tuple[str, str], Handler] = {}


def register_handler(module: str, action: str, handler: Handler) -> None:
    _HANDLERS[(module, action)] = handler


def deliver_pending(module: str | None = None) -> list[dict[str, Any]]:
    """投递全部（或指定模块的）待处理联动事件，返回本次处理摘要。"""
    summaries: list[dict[str, Any]] = []
    for event in store.pending_outbox(module):
        summaries.append(deliver_one(event["id"]))
    return summaries


def deliver_one(outbox_id: int) -> dict[str, Any]:
    event = store.get_outbox(outbox_id)
    if event is None:
        return {"id": outbox_id, "status": "missing", "message": "联动事件不存在"}
    if event["status"] == OUTBOX_DONE:
        # 已受理/已完成的事件只回原结果，重放绝不重复生效。
        return {
            "id": outbox_id,
            "status": OUTBOX_DONE,
            "message": "联动事件已完成，回查原结果",
            "result": event["result"],
            "replayed": True,
        }

    handler = _HANDLERS.get((event["module"], event["action"]))
    if handler is None:
        store.mark_outbox(outbox_id, status=event["status"], error="未注册的联动处理器")
        return {
            "id": outbox_id,
            "status": event["status"],
            "message": "未注册的联动处理器",
        }

    try:
        result, error = handler(event)
    except Exception as exc:  # 联动失败要保留待处理，等待后续重放
        store.mark_outbox(outbox_id, status=OUTBOX_PENDING, error=str(exc))
        return {"id": outbox_id, "status": OUTBOX_PENDING, "message": str(exc)}

    if error:
        store.mark_outbox(outbox_id, status=OUTBOX_PENDING, error=error)
        return {"id": outbox_id, "status": OUTBOX_PENDING, "message": error}

    import json

    store.mark_outbox(
        outbox_id, status=OUTBOX_DONE, result=json.dumps(result, ensure_ascii=False)
    )
    return {
        "id": outbox_id,
        "status": OUTBOX_DONE,
        "message": "联动事件处理完成",
        "result": result,
    }
