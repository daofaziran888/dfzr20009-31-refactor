"""统一资源接口：查询、导出、登记和动作按模块 key 分派到领域服务。"""
from __future__ import annotations

import csv
import io
import json
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import StreamingResponse

from app.schemas import ActionPayload, ActionResult, EntryPayload, PageResult, PreviewPayload
from app.services import service_for
from app.store import OUTBOX_DONE, OUTBOX_FAILED, store

router = APIRouter(prefix="/api", tags=["业务资源"])


def require_service(module: str):
    service = service_for(module)
    if service is None:
        raise HTTPException(status_code=404, detail=f"未知业务模块：{module}")
    return service


@router.get("/{module}", response_model=PageResult[dict])
def list_entries(
    module: str,
    request: Request,
    keyword: str | None = Query(default=None),
    status: str | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    size: int = Query(default=20, ge=1, le=200),
) -> PageResult[dict]:
    service = require_service(module)
    filters = {
        key: value.strip()
        for key, value in request.query_params.items()
        if key in service.LIST_FIELDS and value.strip()
    }
    items, total = service.list_entries(
        filters=filters, keyword=keyword, status=status, page=page, size=size)
    return PageResult(items=items, total=total, page=page, size=size)


@router.get("/{module}/export")
def export_entries(
    module: str,
    request: Request,
    keyword: str | None = Query(default=None),
    status: str | None = Query(default=None),
) -> StreamingResponse:
    service = require_service(module)
    filters = {
        key: value.strip()
        for key, value in request.query_params.items()
        if key in service.LIST_FIELDS and value.strip()
    }
    items, _ = service.list_entries(
        filters=filters, keyword=keyword, status=status, page=1, size=1_000_000)
    output = io.StringIO()
    output.write("\ufeff")
    writer = csv.writer(output, lineterminator="\n")
    writer.writerow(["id", *service.LIST_FIELDS, "status"])
    for item in items:
        values = [item.get("id"), *(item.get(field, "") for field in service.LIST_FIELDS),
                  item.get("status", "")]
        writer.writerow([
            "'" + str(value) if str(value or "").startswith(("=", "+", "-", "@")) else value
            for value in values
        ])
    return StreamingResponse(
        iter([output.getvalue()]), media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{module}.csv"'},
    )


@router.get("/{module}/{entry_id}", response_model=dict)
def get_entry(module: str, entry_id: int) -> dict[str, Any]:
    service = require_service(module)
    entry = service.get_entry(entry_id)
    if entry is None:
        raise HTTPException(status_code=404, detail=f"{service.ENTITY} {entry_id} 不存在或已归档")
    return entry


@router.post("/{module}", response_model=ActionResult)
def create_entry(module: str, payload: EntryPayload) -> ActionResult:
    service = require_service(module)
    entry, missing = service.create_entry(payload.values)
    if missing:
        return ActionResult(ok=False, message=f"缺少必填字段：{'、'.join(missing)}")
    return ActionResult(ok=True, message=f"{service.ENTITY}已登记", entry=entry)


@router.post("/{module}/{entry_id}/actions", response_model=ActionResult)
def run_action(module: str, entry_id: int, payload: ActionPayload) -> ActionResult:
    service = require_service(module)
    action = payload.action.strip()
    key = (payload.idempotency_key or "").strip() or None

    # 带幂等凭据的请求先“占坑”：断线重发同一次动作时直接回查原受理结果，
    # 已受理开课不会被重新核销后的审批改写；失败重发则重新走资格判定。
    reserved = None
    if key:
        reserved = store.reserve_outbox(
            module, action, ref_id=entry_id, idempotency_key=key
        )
        if reserved["status"] == OUTBOX_DONE and reserved.get("result"):
            original = reserved["result"]
            return ActionResult(
                ok=original.get("entry") is not None,
                message=original.get("message", "该请求已受理，回查原结果"),
                entry=original.get("entry"),
            )

    entry, message = service.run_action(entry_id, action, idempotency_key=key)

    if reserved is not None:
        if entry is not None:
            store.mark_outbox(
                reserved["id"],
                status=OUTBOX_DONE,
                result=json.dumps(
                    {"entry": entry, "message": message}, ensure_ascii=False
                ),
            )
        else:
            # 业务被资格判定拦下：留下失败凭据但不进入待联动队列，
            # 同一凭据重发仍可重新判定（撤回拨款后禁止开课即落在此处）。
            store.mark_outbox(reserved["id"], status=OUTBOX_FAILED, error=message)

    return ActionResult(ok=entry is not None, message=message, entry=entry)


@router.post("/{module}/{entry_id}/preview")
def preview_entry(module: str, entry_id: int, payload: PreviewPayload) -> dict[str, Any]:
    """开课预看专用入口：只读核验并留预看凭据，不触发状态流转。"""
    service = require_service(module)
    if not hasattr(service, "preview_start"):
        raise HTTPException(status_code=404, detail=f"模块 {module} 不支持预看")
    key = (payload.idempotency_key or "").strip() or None
    return service.preview_start(entry_id, idempotency_key=key)
