"""联动回执与可靠重放路由。

单独成文件并在资源动态路由之前注册，避免被 /{module}/{entry_id} 抢先匹配。
"""
from __future__ import annotations

from fastapi import APIRouter, Query

from app import outbox_delivery
from app.store import store

router = APIRouter(prefix="/api/outbox", tags=["联动回执"])


@router.get("/pending")
def list_pending_outbox(module: str | None = Query(default=None)) -> dict[str, object]:
    """查看等待联动投递的事件（例如撤款后培训联动仍在等结果）。"""
    return {"items": store.pending_outbox(module)}


@router.get("/receipts")
def list_outbox_receipts(limit: int = Query(default=100, ge=1, le=500)) -> dict[str, object]:
    """查看全部动作/联动回执，用于断线后核对原课程与当时拨款。"""
    return {"items": store.list_outbox(limit)}


@router.post("/{outbox_id}/replay")
def replay_outbox(outbox_id: int) -> dict[str, object]:
    """重放单条联动事件：已完成只回原结果，失败则继续把这笔停止办完。"""
    return outbox_delivery.deliver_one(outbox_id)


@router.post("/deliver-pending")
def deliver_pending_outbox(module: str | None = Query(default=None)) -> dict[str, object]:
    """恢复后批量重放全部待处理联动事件。"""
    return {"items": outbox_delivery.deliver_pending(module)}
