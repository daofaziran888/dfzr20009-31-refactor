"""作品收录领域服务：收录作品时校验所用技艺须在技艺库已确认，确认后可用于展览。"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.store import store


class ArtifactService(BaseModuleService):
    MODULE = "artifact"
    ENTITY = "作品"
    OPERATION_TERM = "收录作品"
    ACTION_HOLD = None
    LIST_FIELDS = ["作品名称", "创作年份", "所用技法", "收藏地点", "登记编号", "负责人", "生效版本", "备注说明"]
    REQUIRED_FIELDS = ["作品名称", "创作年份", "所用技法"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"收录作品": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def _create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        # 校验所用技艺是否存在于技艺库中且已确认
        technique_id = values.get("technique_id")
        if technique_id is not None:
            tid = int(technique_id) if not isinstance(technique_id, int) else technique_id
            technique = store.find("technique", tid)
            if technique is None:
                return None, [f"所用技艺ID {technique_id} 在技艺库中不存在"]
            if technique.get("status") != "已确认":
                return None, [f"所用技艺 {technique.get('工序名称', '')} 尚未确认，作品须基于已确认技艺收录"]
            # 自动填充所用技法字段
            values["所用技法"] = technique.get("工序名称", values.get("所用技法", ""))

        entry, missing = super()._create_entry(values)
        if entry:
            entry["artifact_status_verified"] = False
        return entry, missing

    def run_action(
        self,
        entry_id: int,
        action: str,
        *,
        idempotency_key: str | None = None,
    ) -> tuple[dict[str, Any] | None, str]:
        with store.edit(self.MODULE):
            result = self._run_action(entry_id, action)
            if result[0] is None:
                return result
            entry = result[0]
            # 收录作品(确认)时标记作品状态已验证
            if action == "收录作品":
                entry["artifact_status_verified"] = True
        # 撤回作品时联动撤回关联展览和发布
        if action == "撤回记录":
            with store.edit("exhibition"):
                exhibitions = store.cross_ref("exhibition", "artifact_id", entry_id)
                for ex in exhibitions:
                    if ex.get("status") == "已确认":
                        ex["status"] = "已撤回"
                        ex["pending"] = False
                        ex["abnormal"] = True
            with store.edit("publish"):
                publish_records = store.cross_ref("publish", "artifact_id", entry_id)
                for pb in publish_records:
                    if pb.get("status") == "已确认":
                        pb["status"] = "已撤回"
                        pb["pending"] = False
                        pb["abnormal"] = True
        return result

    def domain_snapshot(self) -> dict[str, Any]:
        base = super().domain_snapshot()
        rows = store.rows(self.MODULE)
        base["verified"] = sum(1 for r in rows if r.get("artifact_status_verified"))
        return base