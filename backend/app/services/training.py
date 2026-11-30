"""培训课程领域服务。

开课核验把“拨款存在性、状态、核销标志”统一收拢到 app.eligibility，
开课预看与正式开课登记共用同一份资格判定：

- 开课预看：只读，不改课程状态，单独留预看凭据，不能当成已经开课；
- 开课登记：正式开课，留带拨款快照的开课回执；同一幂等凭据重复提交只
  回查原受理结果，重新核销后另发起新的开课才会取得新的审批。
"""
from __future__ import annotations

import json
from typing import Any

from app.eligibility import evaluate_funding
from app.services.base import BaseModuleService
from app.store import OUTBOX_DONE, store

PREVIEW_ACTION = "开课预看"
START_ACTION = "开课登记"


class TrainingService(BaseModuleService):
    MODULE = "training"
    ENTITY = "课程"
    OPERATION_TERM = "开课登记"
    ACTION_HOLD = None
    LIST_FIELDS = ["课程名称", "授课师傅", "学时安排", "招收人数", "登记编号", "负责人", "生效版本", "备注说明"]
    REQUIRED_FIELDS = ["课程名称", "授课师傅", "学时安排"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    # 预看不是状态流转，不放进 ACTION_RULES，避免被通用动作当成开课。
    ACTION_RULES = {"开课登记": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    # ---------------- 入口一：开课预看（只读凭据） ----------------

    def preview_start(self, entry_id: int, idempotency_key: str | None = None) -> dict[str, Any]:
        """预看只做资格判定并留凭据，课程状态保持不变。"""
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return {"ok": False, "message": f"{self.ENTITY} {entry_id} 不存在或已归档",
                    "entry": None, "eligibility": None}

        decision = evaluate_funding(entry.get("funding_id"))
        payload = {
            "module": self.MODULE,
            "ref_id": entry_id,
            "course": entry.get("课程名称", ""),
            "funding_id": entry.get("funding_id"),
            "eligibility": decision,
        }
        receipt = store.reserve_outbox(
            self.MODULE,
            PREVIEW_ACTION,
            ref_id=entry_id,
            idempotency_key=idempotency_key,
            request_payload=json.dumps(payload, ensure_ascii=False),
            status=OUTBOX_DONE,  # 预看本身即完成的凭据，无需联动投递
        )
        return {
            "ok": decision["eligible"],
            "message": decision["reason"],
            "entry": entry,
            "eligibility": decision,
            "preview_receipt_id": receipt["id"],
            "preview_only": True,
        }

    # ---------------- 入口二：正式开课登记（可开课状态流转） ----------------

    def run_action(
        self,
        entry_id: int,
        action: str,
        *,
        idempotency_key: str | None = None,
    ) -> tuple[dict[str, Any] | None, str]:
        with store.edit(self.MODULE):
            result = self._run_action(entry_id, action)
            entry, message = result
            if entry is None:
                return result

            if action == START_ACTION:
                # 固化开课回执（含当时拨款快照），断线后可据此核对原课程与拨款。
                decision = evaluate_funding(entry.get("funding_id"))
                entry.setdefault("start_receipts", []).append({
                    "training_id": entry_id,
                    "action": START_ACTION,
                    "funding_id": entry.get("funding_id"),
                    "funding_snapshot": decision["funding"],
                    "course_status": entry.get("status"),
                    "idempotency_key": idempotency_key,
                })
        return entry, message

    def _run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
        target = self.ACTION_RULES.get(action)
        if target is None:
            return None, f"动作「{action}」不属于{self.MODULE}可执行范围"

        # 正式开课前走与预看完全相同的统一资格判定。
        if action == START_ACTION:
            decision = evaluate_funding(entry.get("funding_id"))
            if not decision["eligible"]:
                return None, decision["reason"]

        entry["status"] = target
        entry["pending"] = target not in ("已确认", self.STATUS_ORDER[-1])
        entry["abnormal"] = action in self.NEGATIVE_ACTIONS
        return entry, f"{self.ENTITY}已{action}"

    def domain_snapshot(self) -> dict[str, Any]:
        base = super().domain_snapshot()
        rows = store.rows(self.MODULE)
        base["with_funding"] = sum(1 for r in rows if r.get("funding_id"))
        base["started"] = sum(1 for r in rows if r.get("start_receipts"))
        return base


def close_training_for_withdraw(event: dict[str, Any]) -> tuple[dict[str, Any], str | None]:
    """撤款联动处理器：用同一份资格判定实际结束原批准的课程。

    已批准但未开课的班（已确认、尚无开课回执）同样在此结束；已经结束的
    课程保持停课。处理器是幂等的，撤回重放不会重复改写邻班等无关记录。
    """
    payload = event.get("request_payload") or {}
    funding_id = payload.get("funding_id")
    decision = evaluate_funding(funding_id)
    closed: list[dict[str, Any]] = []
    with store.edit("training"):
        trainings = store.cross_ref("training", "funding_id", funding_id)
        for tr in trainings:
            if tr.get("status") == "已撤回":
                continue
            tr["status"] = "已撤回"
            tr["pending"] = False
            tr["abnormal"] = True
            tr["closure"] = {
                "reason": decision["reason"],
                "funding_id": funding_id,
                "eligibility_code": decision["code"],
                "source_event": event.get("id"),
                "had_started": bool(tr.get("start_receipts")),
            }
            closed.append({"training_id": tr["id"], "课程名称": tr.get("课程名称", "")})
    if not closed:
        return {"funding_id": funding_id, "closed": [], "note": "关联课程均已停课"}, None
    return {"funding_id": funding_id, "closed": closed}, None
