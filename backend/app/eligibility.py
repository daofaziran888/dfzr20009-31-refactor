"""培训课程关联拨款的统一资格判定。

开课预看（只读）与正式开课登记共用同一份资格判定，撤款联动结束原批准时
也复用它。判定只回答三件事：拨款是否存在、状态是否有效、是否已核销。
本模块不直接改任何业务记录，保证两个入口语义一致。
"""
from __future__ import annotations

from typing import Any

from app.store import store

# 资格判定的权威口径：拨款必须处于“已确认”且带核销标志。
FUNDING_ELIGIBLE_STATUS = "已确认"
FUNDING_WITHDRAWN_STATUS = "已撤回"


def evaluate_funding(funding_id: Any) -> dict[str, Any]:
    """返回某次资格判定的结构化凭据。

    结果里同时给出判定时的拨款快照，开课回执据此固化“当时拨款”，
    后续重新核销不会改写已经受理的历史回执。
    """
    if not funding_id:
        return {
            "eligible": True,
            "code": "no_funding",
            "reason": "课程未关联传承经费，按无拨款课程核验",
            "funding": None,
        }

    funding = store.find("funding", int(funding_id))
    if funding is None:
        return {
            "eligible": False,
            "code": "funding_missing",
            "reason": f"关联经费ID {funding_id} 不存在",
            "funding": None,
        }

    source = funding.get("拨款来源", "")
    snapshot = {
        "funding_id": funding.get("id"),
        "拨款来源": source,
        "金额": funding.get("金额"),
        "用途说明": funding.get("用途说明"),
        "status": funding.get("status"),
        "is_verified": bool(funding.get("is_verified")),
    }

    if funding.get("status") == FUNDING_WITHDRAWN_STATUS:
        return {
            "eligible": False,
            "code": "funding_withdrawn",
            "reason": f"关联经费 {source} 已撤回，撤款禁止开课",
            "funding": snapshot,
        }
    if funding.get("status") != FUNDING_ELIGIBLE_STATUS:
        return {
            "eligible": False,
            "code": "funding_status_invalid",
            "reason": (
                f"关联经费 {source} 状态为 {funding.get('status', '')}，须先核销经费"
            ),
            "funding": snapshot,
        }
    if not funding.get("is_verified"):
        return {
            "eligible": False,
            "code": "funding_not_verified",
            "reason": f"关联经费 {source} 尚未核销，课程无法开课",
            "funding": snapshot,
        }

    return {
        "eligible": True,
        "code": "eligible",
        "reason": f"关联经费 {source} 已确认且已核销，具备开课资格",
        "funding": snapshot,
    }


def is_funding_eligible(funding_id: Any) -> bool:
    """布尔口径，供发料/转领等只需“行不行”的调用方使用。"""
    return evaluate_funding(funding_id)["eligible"]
