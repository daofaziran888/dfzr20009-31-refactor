"""开课资格判定重构的专项测试。

覆盖：预看/正式开课共用资格判定、预看不等于开课、幂等受理回执、
撤款联动可靠投递与重放、撤款禁止开课、备料凭据占用与邻班转领。
"""
from __future__ import annotations

import json
import sqlite3
import tempfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.seed import SEED_ROWS
from app.services import training as training_module
from app.store import store

client = TestClient(app)


@pytest.fixture(autouse=True)
def setup_db(monkeypatch):
    tmpdir = tempfile.mkdtemp()
    db_path = f"{tmpdir}/test_refactor.sqlite3"
    monkeypatch.setenv("WORKBENCH_DB", db_path)

    p = Path(db_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(str(p))
    db.execute("CREATE TABLE IF NOT EXISTS modules (name TEXT PRIMARY KEY, records TEXT NOT NULL)")
    db.executemany(
        "INSERT OR IGNORE INTO modules VALUES (?,?)",
        [(name, json.dumps(rows, ensure_ascii=False)) for name, rows in SEED_ROWS.items()],
    )
    db.commit()
    db.close()

    store.path = p
    store.active.set(None)
    store.__init__()
    yield


# ==================== 1. 两个入口共用同一份资格判定 ====================

def test_preview_before_and_after_verification_uses_shared_gate():
    """核销前后各读一次预看：预看只判定不改状态，并各自留凭据。"""
    before = client.post("/api/training/4/preview", json={}).json()
    assert before["ok"] is False
    assert before["preview_only"] is True
    assert before["eligibility"]["code"] == "funding_status_invalid"
    first_receipt = before["preview_receipt_id"]

    # 预看不能当成已经开课。
    assert store.find("training", 4)["status"] == "待确认"
    assert not store.find("training", 4).get("start_receipts")

    client.post("/api/funding/4/actions", json={"action": "核销经费"})
    after = client.post("/api/training/4/preview", json={}).json()
    assert after["ok"] is True
    assert after["eligibility"]["code"] == "eligible"
    assert after["preview_receipt_id"] != first_receipt  # 两次预看分别留凭据
    assert store.find("training", 4)["status"] == "待确认"  # 仍未开课


def test_preview_and_formal_start_share_one_judgment():
    """正式开课与预看对同一未核销拨款给出同一判定口径。"""
    client.post("/api/funding/4/actions", json={"action": "核销经费"})
    preview = client.post("/api/training/4/preview", json={}).json()
    start = client.post("/api/training/4/actions", json={"action": "开课登记"}).json()
    assert preview["ok"] is True
    assert start["ok"] is True
    assert store.find("training", 4)["status"] == "已确认"


def test_preview_does_not_change_status_even_when_eligible():
    client.post("/api/funding/4/actions", json={"action": "核销经费"})
    client.post("/api/training/4/preview", json={})
    assert store.find("training", 4)["status"] == "待确认"


# ==================== 2. 正式开课回执与幂等 ====================

def test_start_persists_funding_snapshot_receipt():
    resp = client.post(
        "/api/training/1/actions",
        json={"action": "开课登记", "idempotency_key": "start-1"},
    ).json()
    assert resp["ok"] is True
    receipt = store.find("training", 1)["start_receipts"][0]
    assert receipt["funding_id"] == 1
    assert receipt["funding_snapshot"]["status"] == "已确认"
    assert receipt["funding_snapshot"]["is_verified"] is True


def test_same_idempotency_key_returns_original_result_without_new_approval():
    client.post("/api/training/1/actions",
                json={"action": "开课登记", "idempotency_key": "dup-1"})
    client.post("/api/training/1/actions",
                json={"action": "开课登记", "idempotency_key": "dup-1"})
    # 同一次开课只产生一份回执。
    assert len(store.find("training", 1)["start_receipts"]) == 1
    receipt = store.get_outbox_by_key("dup-1")
    assert receipt["status"] == "done"


def test_accepted_receipt_survives_withdraw_and_reverify():
    """已受理回执在撤回并重新核销后，同 key 只回原结果，不被新审批改写。"""
    client.post("/api/training/2/actions",
                json={"action": "开课登记", "idempotency_key": "accept-2"})
    client.post("/api/funding/2/actions", json={"action": "撤回记录"})
    client.post("/api/funding/2/actions", json={"action": "核销经费"})

    replayed = client.post("/api/training/2/actions",
                           json={"action": "开课登记", "idempotency_key": "accept-2"}).json()
    assert replayed["ok"] is True
    # 课程实时状态仍是停课，重放没有用新审批覆盖历史。
    assert store.find("training", 2)["status"] == "已撤回"
    assert len(store.find("training", 2)["start_receipts"]) == 1

    # 只有新的开课凭据才取得新的审批。
    fresh = client.post("/api/training/2/actions",
                        json={"action": "开课登记", "idempotency_key": "fresh-2"}).json()
    assert fresh["ok"] is True
    assert len(store.find("training", 2)["start_receipts"]) == 2


def test_failed_start_keeps_error_receipt_and_can_rejudge():
    resp = client.post("/api/training/4/actions",
                       json={"action": "开课登记", "idempotency_key": "fail-4"})
    assert resp.json()["ok"] is False
    record = store.get_outbox_by_key("fail-4")
    assert record["status"] == "failed"
    assert "须先核销经费" in record["last_error"]

    # 核销后用同一凭据重发：失败凭据不挡路，重新判定并成功。
    client.post("/api/funding/4/actions", json={"action": "核销经费"})
    again = client.post("/api/training/4/actions",
                        json={"action": "开课登记", "idempotency_key": "fail-4"}).json()
    assert again["ok"] is True


# ==================== 3. 撤款禁止开课与可靠联动 ====================

def test_withdrawn_funding_blocks_start_through_shared_gate():
    client.post("/api/funding/1/actions", json={"action": "撤回记录"})
    resp = client.post("/api/training/1/actions", json={"action": "开课登记"})
    assert resp.json()["ok"] is False
    assert "已撤回，撤款禁止开课" in resp.json()["message"]


def test_withdraw_enqueues_linkage_and_closes_training_via_same_judgment():
    resp = client.post("/api/funding/1/actions", json={"action": "撤回记录"})
    assert resp.json()["ok"] is True
    training = store.find("training", 1)
    assert training["status"] == "已撤回"
    assert training["closure"]["eligibility_code"] == "funding_withdrawn"
    # 联动事件已完成并留痕。
    pending = client.get("/api/outbox/pending").json()["items"]
    assert pending == []


def test_withdraw_closes_approved_but_not_started_class():
    """已批准但未开课的班（无开课回执）也由同一份资格判定实际结束。"""
    # 课程4 先提交确认成为已批准但未开课。
    client.post("/api/funding/4/actions", json={"action": "核销经费"})
    client.post("/api/training/4/actions", json={"action": "提交确认"})
    assert store.find("training", 4).get("start_receipts") is None

    client.post("/api/funding/4/actions", json={"action": "撤回记录"})
    training = store.find("training", 4)
    assert training["status"] == "已撤回"
    assert training["closure"]["had_started"] is False


def test_linkage_failure_is_retained_and_replay_finishes_the_stop(monkeypatch):
    """联动失败/回复丢失：撤回仍成立，恢复后重放把停课办完。"""
    original = training_module.close_training_for_withdraw
    state = {"fail": True}

    def flaky(event):
        if state["fail"]:
            state["fail"] = False
            raise RuntimeError("培训联动通道不可用")
        return original(event)

    monkeypatch.setattr(training_module, "close_training_for_withdraw", flaky)
    import app.outbox_delivery as delivery
    monkeypatch.setitem(delivery._HANDLERS, ("training", "撤款联动停课"), flaky)

    assert client.post("/api/funding/1/actions", json={"action": "撤回记录"}).json()["ok"]
    assert store.find("funding", 1)["status"] == "已撤回"  # 财务停止已成立
    assert store.find("training", 1)["status"] == "已确认"  # 联动尚未完成

    pending = client.get("/api/outbox/pending").json()["items"]
    assert len(pending) == 1
    event_id = pending[0]["id"]

    replayed = client.post(f"/api/outbox/{event_id}/replay").json()
    assert replayed["status"] == "done"
    assert store.find("training", 1)["status"] == "已撤回"

    # 再次重放只回原结果。
    again = client.post(f"/api/outbox/{event_id}/replay").json()
    assert again["replayed"] is True


def test_replay_does_not_touch_neighbor_approval():
    """原撤回重送不会撤掉邻班基于独立拨款的接货批准。"""
    client.post("/api/funding/1/actions", json={"action": "撤回记录"})
    claim = client.post("/api/material", json={"values": {
        "record_kind": "transfer_claim", "原料名称": "生漆转领", "产地来源": "闽侯",
        "采购数量": 10, "source_material_id": 4, "target_funding_id": 2,
    }}).json()
    claim_id = claim["entry"]["id"]
    handled = client.post(f"/api/material/{claim_id}/actions",
                          json={"action": "受理接货"}).json()
    assert handled["ok"] is True

    client.post("/api/outbox/deliver-pending")
    assert store.find("material", claim_id)["status"] == "已确认"


# ==================== 4. 备料凭据、占用与邻班转领 ====================

def test_loaded_voucher_is_occupied_but_not_outbound():
    material = store.find("material", 4)
    assert material["voucher_verified"] is True
    assert material["voucher"] == "VOUCH-0004"
    assert material["status"] == "占用中"
    assert material["occupied"] is True


def test_outbound_blocked_when_funding_withdrawn_and_not_started():
    """撤款班不能凭原批准发料：出库被资格判定拦下，占用仍由库房保留。"""
    client.post("/api/funding/4/actions", json={"action": "撤回记录"})
    resp = client.post("/api/material/4/actions", json={"action": "办理出库"})
    assert resp.json()["ok"] is False
    assert "资格判定" in resp.json()["message"]
    assert store.find("material", 4)["status"] == "占用中"


def test_transfer_claim_requires_independent_eligible_funding():
    # 已撤回拨款不能作为邻班接货额度。
    client.post("/api/funding/4/actions", json={"action": "撤回记录"})
    rejected = client.post("/api/material", json={"values": {
        "record_kind": "transfer_claim", "原料名称": "无效", "产地来源": "x",
        "采购数量": 1, "source_material_id": 4, "target_funding_id": 4,
    }})
    assert rejected.json()["ok"] is False

    # 独立有效拨款可以提交接货申请。
    claim = client.post("/api/material", json={"values": {
        "record_kind": "transfer_claim", "原料名称": "生漆转邻班", "产地来源": "闽侯",
        "采购数量": 20, "source_material_id": 4, "target_funding_id": 2,
    }}).json()
    assert claim["ok"] is True
    assert claim["entry"]["status"] == "待确认"


def test_handling_claim_releases_occupation_and_outbounds_to_neighbor():
    claim = client.post("/api/material", json={"values": {
        "record_kind": "transfer_claim", "原料名称": "生漆转邻班", "产地来源": "闽侯",
        "采购数量": 20, "source_material_id": 4, "target_funding_id": 2,
    }}).json()
    claim_id = claim["entry"]["id"]

    handled = client.post(f"/api/material/{claim_id}/actions",
                          json={"action": "受理接货"}).json()
    assert handled["ok"] is True

    source = store.find("material", 4)
    assert source["status"] == "已出库"
    assert source["occupation_released"] is True  # 库管负责解开原占用
    assert source["released_to_funding_id"] == 2
    assert store.find("material", claim_id)["status"] == "已确认"

    # 占用已解开，不能重复转领同一批实物。
    duplicate = client.post("/api/material", json={"values": {
        "record_kind": "transfer_claim", "原料名称": "重复", "产地来源": "x",
        "采购数量": 1, "source_material_id": 4, "target_funding_id": 2,
    }})
    assert duplicate.json()["ok"] is False


def test_claim_rechecks_funding_at_handling_time():
    """受理时邻班拨款若已失效，转领不生效，原占用保持不解开。"""
    claim = client.post("/api/material", json={"values": {
        "record_kind": "transfer_claim", "原料名称": "生漆转邻班", "产地来源": "闽侯",
        "采购数量": 20, "source_material_id": 4, "target_funding_id": 2,
    }}).json()
    claim_id = claim["entry"]["id"]

    # 受理前邻班拨款被撤回。
    client.post("/api/funding/2/actions", json={"action": "撤回记录"})
    handled = client.post(f"/api/material/{claim_id}/actions",
                          json={"action": "受理接货"})
    assert handled.json()["ok"] is False
    assert store.find("material", 4)["status"] == "占用中"


def test_active_started_course_can_outbound_but_stopped_cannot_use_old_approval():
    """有效开课可发料；撤款停课后即使有历史开课回执，也不能再用原批准发料。"""
    # 课程1/经费1 已核销，正式开课后处于有效开课，可办理出库。
    client.post("/api/training/1/actions",
                json={"action": "开课登记", "idempotency_key": "out-1"})
    # 为课程1准备一批已验收、已装车的备料。
    with store.edit("material"):
        m = store.find("material", 4)
        m["funding_id"] = 1
        m["training_id"] = 1
    ok = client.post("/api/material/4/actions", json={"action": "办理出库"})
    assert ok.json()["ok"] is True
    assert store.find("material", 4)["status"] == "已出库"

    # 另备一批装车未出库的备料，随后撤款停课：历史开课回执不能再用于发料。
    with store.edit("material"):
        rows = store.rows("material")
        new_id = max(int(r["id"]) for r in rows) + 1
        rows.append({
            "id": new_id, "status": "占用中", "pending": False, "abnormal": False,
            "原料名称": "备用生漆", "产地来源": "闽侯", "采购数量": 5,
            "voucher": f"VOUCH-{new_id:04d}", "voucher_verified": True, "occupied": True,
            "funding_id": 1, "training_id": 1,
        })
    client.post("/api/funding/1/actions", json={"action": "撤回记录"})
    blocked = client.post(f"/api/material/{new_id}/actions", json={"action": "办理出库"})
    assert blocked.json()["ok"] is False
    assert "原批准" in blocked.json()["message"]
    assert store.find("material", new_id)["status"] == "占用中"
