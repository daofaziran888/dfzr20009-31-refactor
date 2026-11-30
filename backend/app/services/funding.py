"""传承经费领域服务：核销经费时校验拨款有效率，被培训课程引用。

撤款不直接在请求线程里硬联动，而是登记可靠联动事件：即使培训联动暂时
失败或回复丢失，财务侧的撤回回执已经落库，随后重放 outbox 即可把课程
停课办完。撤款是否禁止开课由 app.eligibility 的统一资格判定回答。
"""
from __future__ import annotations

import json
from typing import Any

from app.outbox_delivery import deliver_one, register_handler
from app.services.base import BaseModuleService
from app.services.training import close_training_for_withdraw
from app.store import store

WITHDRAW_ACTION = "撤回记录"
VERIFY_ACTION = "核销经费"
TRAINING_LINK_ACTION = "撤款联动停课"

# 注册撤款 → 培训停课的可靠联动处理器。
register_handler("training", TRAINING_LINK_ACTION, close_training_for_withdraw)


class FundingService(BaseModuleService):
    MODULE = "funding"
    ENTITY = "经费记录"
    OPERATION_TERM = "核销经费"
    ACTION_HOLD = None
    LIST_FIELDS = ["拨款来源", "金额", "用途说明", "审核日期", "登记编号", "负责人", "生效版本", "备注说明"]
    REQUIRED_FIELDS = ["拨款来源", "金额", "用途说明"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"核销经费": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def run_action(
        self,
        entry_id: int,
        action: str,
        *,
        idempotency_key: str | None = None,
    ) -> tuple[dict[str, Any] | None, str]:
        linkage_event_id: int | None = None
        with store.edit(self.MODULE):
            result = self._run_action(entry_id, action)
            if result[0] is None:
                return result
            entry = result[0]
            # 核销经费时标记为已验证（“已确认且已核销”规则保持原义）。
            if action == VERIFY_ACTION:
                entry["is_verified"] = True

            # 撤回与联动事件在同一事务落库：即使随后培训联动失败或回复丢失，
            # 财务侧撤回回执和待处理事件都已持久，重放 outbox 即可接着办完。
            if action == WITHDRAW_ACTION:
                payload = json.dumps(
                    {"funding_id": entry_id, "拨款来源": entry.get("拨款来源", "")},
                    ensure_ascii=False,
                )
                event = store.reserve_outbox(
                    "training",
                    TRAINING_LINK_ACTION,
                    ref_id=entry_id,
                    request_payload=payload,
                )
                linkage_event_id = event["id"]
                entry["linkage_event_ids"] = [
                    *entry.get("linkage_event_ids", []), linkage_event_id
                ]

        # 提交后尽力立即联动：成功即原义级联停课；失败保留待处理事件，
        # 财务撤回仍成立，随后由 deliver-pending/replay 接着办完。
        if linkage_event_id is not None:
            deliver_one(linkage_event_id)
        return result

    def domain_snapshot(self) -> dict[str, Any]:
        base = super().domain_snapshot()
        rows = store.rows(self.MODULE)
        base["verified"] = sum(1 for r in rows if r.get("is_verified"))
        return base
