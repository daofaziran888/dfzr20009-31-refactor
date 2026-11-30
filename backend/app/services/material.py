"""原料采购/备料领域服务。

在通用骨架之外补齐备料凭据与跨班转领：
- 库房验收得到可验真凭据（voucher）；
- 实物装车只形成“占用”，尚未出库，占用由库房负责解开；
- 撤款班不能凭原批准发料，已装车实物可转领给持有独立有效拨款的邻班；
- 邻班先提交接货申请（待受理），库管用已装车凭据+邻班有效额度一起办理
  转领，转领成功才释放原备料占用，原撤回重送不会撤掉邻班的批准。
"""
from __future__ import annotations

from typing import Any

from app.eligibility import is_funding_eligible
from app.services.base import BaseModuleService
from app.store import store


class MaterialService(BaseModuleService):
    MODULE = "material"
    ENTITY = "采购记录"
    OPERATION_TERM = "验收原料"
    ACTION_HOLD = None
    LIST_FIELDS = ["原料名称", "产地来源", "采购数量", "验收标准", "登记编号", "负责人", "生效版本", "备注说明"]
    REQUIRED_FIELDS = ["原料名称", "产地来源", "采购数量"]
    # 在四态之外补入备料占用态：装车未出库。
    STATUS_ORDER = ["草稿", "待确认", "已确认", "占用中", "已出库", "已撤回"]
    ACTION_RULES = {
        "验收原料": "已确认",
        "备料占用": "占用中",
        "办理出库": "已出库",
        "提交确认": "待确认",
        "撤回记录": "已撤回",
    }
    NEGATIVE_ACTIONS = ["撤回记录"]

    def _create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        # 邻班接货申请：校验邻班拨款独立且当前有效，再落成“待受理”申请。
        is_claim = values.get("record_kind") == "transfer_claim"
        if is_claim:
            target_funding_id = values.get("target_funding_id")
            if not target_funding_id:
                return None, ["邻班接货须指定独立有效拨款"]
            if not is_funding_eligible(target_funding_id):
                return None, ["邻班拨款未通过资格判定，无法受理接货申请"]
            source_material_id = values.get("source_material_id")
            source = store.find("material", int(source_material_id)) if source_material_id else None
            if source is None:
                return None, ["转领凭据对应的原备料不存在"]
            if source.get("status") != "占用中":
                return None, ["原备料尚未装车占用，不能办理转领"]

        entry, missing = super()._create_entry(values)
        if entry and is_claim:
            # 通用骨架只落 LIST_FIELDS，接货申请的跨模块引用与状态在此补齐。
            entry["record_kind"] = "transfer_claim"
            entry["source_material_id"] = int(values["source_material_id"])
            entry["target_funding_id"] = int(values["target_funding_id"])
            entry["voucher"] = f"CLAIM-{entry['id']:04d}"
            entry["status"] = "待确认"
            entry["pending"] = True
        return entry, missing

    def run_action(
        self,
        entry_id: int,
        action: str,
        *,
        idempotency_key: str | None = None,
    ) -> tuple[dict[str, Any] | None, str]:
        with store.edit(self.MODULE):
            entry = store.find(self.MODULE, entry_id)
            if entry is None:
                return None, f"{self.ENTITY} {entry_id} 不存在或已归档"

            if entry.get("record_kind") == "transfer_claim":
                return self._run_claim_action(entry, action)
            return self._run_material_action(entry, action)

    def _run_claim_action(self, entry: dict[str, Any], action: str) -> tuple[dict[str, Any] | None, str]:
        if action != "受理接货":
            return None, f"接货申请仅支持「受理接货」，不能执行「{action}」"
        if entry.get("status") not in ("待确认",):
            return None, f"接货申请当前为{entry.get('status')}，无需重复受理"

        # 受理时再次核验邻班拨款仍独立有效，并核对原备料仍处于装车占用。
        target_funding_id = entry.get("target_funding_id")
        if not is_funding_eligible(target_funding_id):
            return None, "邻班拨款已失效，转领不能生效"
        source = store.find("material", int(entry["source_material_id"]))
        if source is None:
            return None, "原备料不存在，无法转领"
        if source.get("status") != "占用中":
            return None, f"原备料当前为{source.get('status')}，占用已解开，不能重复转领"

        # 库管解开原备料占用并把实物转到邻班额度下出库。
        source["status"] = "已出库"
        source["pending"] = False
        source["abnormal"] = False
        source["occupation_released"] = True
        source["released_to_claim_id"] = entry["id"]
        source["released_to_funding_id"] = target_funding_id

        entry["status"] = "已确认"
        entry["pending"] = False
        entry["abnormal"] = False
        entry["handled_material_id"] = source["id"]
        return entry, "接货申请已受理，原备料占用已解开并向邻班出库"

    def _run_material_action(self, entry: dict[str, Any], action: str) -> tuple[dict[str, Any] | None, str]:
        target = self.ACTION_RULES.get(action)
        if target is None:
            return None, f"动作「{action}」不属于{self.MODULE}可执行范围"

        if action == "验收原料":
            # 库房可验真凭据：验收通过即生成凭证号，供装车与转领核对。
            entry["voucher"] = entry.get("voucher") or f"VOUCH-{entry['id']:04d}"
            entry["voucher_verified"] = True

        if action == "备料占用":
            if entry.get("status") not in ("已确认",):
                return None, f"当前状态{entry.get('status')}不能装车，须先验收"
            entry["occupied"] = True

        if action == "办理出库":
            # 撤款禁止开课同样禁止凭原批准发料：出库必须有有效拨款，
            # 且课程当前仍处于有效开课（已确认且有开课回执），或已通过邻班转领受理。
            # 历史开课回执在课程停课后不再构成发料依据，不能再用原批准发料。
            funding_id = entry.get("funding_id")
            if not funding_id:
                return None, "备料未关联拨款，不能办理出库"
            if not is_funding_eligible(funding_id):
                return None, "关联拨款未通过资格判定（已撤回/未核销），禁止凭原批准发料"
            training_id = entry.get("training_id")
            active_start = False
            if training_id:
                training = store.find("training", int(training_id))
                active_start = bool(
                    training
                    and training.get("status") == "已确认"
                    and training.get("start_receipts")
                )
            transferred = bool(entry.get("released_to_claim_id"))
            if not active_start and not transferred:
                return None, "课程未处于有效开课且无转领受理，不能凭原批准发料"
            entry["occupied"] = False

        entry["status"] = target
        entry["pending"] = target not in ("已确认", "已出库", self.STATUS_ORDER[-1])
        entry["abnormal"] = action in self.NEGATIVE_ACTIONS
        return entry, f"{self.ENTITY}已{action}"
