"""Durable module records; a write transaction holds its snapshot through validation.

模块业务记录保存在 modules 表；跨模块联动回执与幂等凭据保存在 outbox 表。
outbox 只记录“动作/联动事件”的回执，模块本身的写入仍然只能在 edit() 事务里发生。
"""

from contextlib import closing, contextmanager
from contextvars import ContextVar
import json
import os
from pathlib import Path
import sqlite3
from typing import Any

from app.seed import SEED_ROWS

OUTBOX_PENDING = "pending"
OUTBOX_DONE = "done"
OUTBOX_FAILED = "failed"
OUTBOX_DEAD = "dead"


class Store:
    def __init__(self):
        self.path = Path(os.environ.get("WORKBENCH_DB", "runtime/workbench.sqlite3"))
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.active = ContextVar("workbench_transaction", default=None)
        with closing(self.connect()) as db, db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS modules (name TEXT PRIMARY KEY, records TEXT NOT NULL)"
            )
            db.execute(
                """
                CREATE TABLE IF NOT EXISTS outbox (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    module TEXT NOT NULL,
                    ref_id INTEGER,
                    action TEXT NOT NULL,
                    idempotency_key TEXT,
                    status TEXT NOT NULL,
                    request_payload TEXT NOT NULL DEFAULT '',
                    result TEXT NOT NULL DEFAULT '',
                    attempts INTEGER NOT NULL DEFAULT 0,
                    last_error TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            db.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_outbox_idempotency_key "
                "ON outbox(idempotency_key) WHERE idempotency_key IS NOT NULL"
            )
            db.executemany(
                "INSERT OR IGNORE INTO modules VALUES (?,?)",
                [
                    (name, json.dumps(rows, ensure_ascii=False))
                    for name, rows in SEED_ROWS.items()
                ],
            )

    def connect(self):
        return sqlite3.connect(self.path, timeout=10)

    @contextmanager
    def edit(self, module):
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            records = self.read(db, module)
            token = self.active.set((db, module, records))
            snapshot = json.dumps(records, ensure_ascii=False)
            try:
                yield
                db.execute(
                    "UPDATE modules SET records=? WHERE name=?",
                    (json.dumps(records, ensure_ascii=False), module),
                )
            except Exception:
                # 业务校验失败时把内存改动回滚到进入事务前的快照，
                # 保证“已受理回执不会被后续失败改写”，联动重试也能反复进行。
                restored = json.loads(snapshot)
                records[:] = restored
                raise
            finally:
                self.active.reset(token)

    @staticmethod
    def read(db, module):
        row = db.execute(
            "SELECT records FROM modules WHERE name=?", (module,)
        ).fetchone()
        return json.loads(row[0]) if row else []

    def module_names(self):
        return sorted(SEED_ROWS)

    def rows(self, module):
        active = self.active.get()
        if active:
            db, current, records = active
            return records if module == current else self.read(db, module)
        with closing(self.connect()) as db:
            return self.read(db, module)

    def find(self, module, entry_id):
        return next((row for row in self.rows(module) if row["id"] == entry_id), None)

    def cross_ref(self, module, field: str, value):
        """跨模块查询：在指定模块中按字段值查找记录。"""
        rows = self.rows(module)
        return [row for row in rows if row.get(field) == value]

    def cross_ref_one(self, module, field: str, value):
        """跨模块查询单条记录。"""
        results = self.cross_ref(module, field, value)
        return results[0] if results else None

    def cross_exists(self, module, field: str, value) -> bool:
        """检查跨模块记录是否存在。"""
        return any(row.get(field) == value for row in self.rows(module))

    def overview(self):
        with closing(self.connect()) as db:
            modules = []
            for key, encoded in db.execute(
                "SELECT name, records FROM modules ORDER BY name"
            ):
                rows = json.loads(encoded)
                modules.append(
                    dict(
                        name=key,
                        created=len(rows),
                        pending=sum(bool(r.get("pending")) for r in rows),
                        abnormal=sum(bool(r.get("abnormal")) for r in rows),
                    )
                )
        cards = [{"label": "业务模块", "value": len(modules)}]
        for field, label in [
            ("created", "记录总数"),
            ("pending", "待处理"),
            ("abnormal", "异常量"),
        ]:
            cards.append({"label": label, "value": sum(row[field] for row in modules)})
        return {"cards": cards, "modules": modules}

    # ---------------- 幂等回执与跨模块联动 outbox ----------------

    @contextmanager
    def _outbox_conn(self):
        """复用当前写事务的连接，避免同一进程内第二个连接抢写锁。"""
        active = self.active.get()
        if active is not None:
            yield active[0]
            return
        # 非事务场景下独立连接并在退出时提交，避免更新随连接关闭丢失。
        with closing(self.connect()) as db, db:
            yield db

    def reserve_outbox(
        self,
        module: str,
        action: str,
        *,
        ref_id: int | None = None,
        idempotency_key: str | None = None,
        request_payload: str = "",
        status: str = OUTBOX_PENDING,
    ) -> dict[str, Any]:
        """登记一条动作/联动回执。

        带 idempotency_key 时是“先占坑再办业务”：同一凭据重复提交只会拿回原回执。
        不带 key 的跨模块联动事件，每次撤回都会新登记一条，等待可靠投递。
        在写事务内调用时随该事务一起提交或回滚。
        """
        from datetime import datetime

        now = datetime.utcnow().isoformat()
        with self._outbox_conn() as db:
            if idempotency_key:
                existing = db.execute(
                    "SELECT * FROM outbox WHERE idempotency_key=?", (idempotency_key,)
                ).fetchone()
                if existing:
                    return self._outbox_row(existing)
            cursor = db.execute(
                "INSERT INTO outbox (module, ref_id, action, idempotency_key, status, "
                "request_payload, result, attempts, last_error, created_at, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (module, ref_id, action, idempotency_key, status, request_payload,
                 "", 0, None, now, now),
            )
            row_id = cursor.lastrowid
            return self._outbox_row(
                db.execute("SELECT * FROM outbox WHERE id=?", (row_id,)).fetchone()
            )

    def get_outbox(self, outbox_id: int) -> dict[str, Any] | None:
        with self._outbox_conn() as db:
            row = db.execute("SELECT * FROM outbox WHERE id=?", (outbox_id,)).fetchone()
            return self._outbox_row(row) if row else None

    def get_outbox_by_key(self, idempotency_key: str) -> dict[str, Any] | None:
        with self._outbox_conn() as db:
            row = db.execute(
                "SELECT * FROM outbox WHERE idempotency_key=?", (idempotency_key,)
            ).fetchone()
            return self._outbox_row(row) if row else None

    def mark_outbox(
        self,
        outbox_id: int,
        *,
        status: str,
        result: str = "",
        error: str | None = None,
    ) -> dict[str, Any] | None:
        from datetime import datetime

        now = datetime.utcnow().isoformat()
        with self._outbox_conn() as db:
            row = db.execute("SELECT * FROM outbox WHERE id=?", (outbox_id,)).fetchone()
            if not row:
                return None
            attempts = row[8] + 1
            db.execute(
                "UPDATE outbox SET status=?, result=?, attempts=?, last_error=?, updated_at=? "
                "WHERE id=?",
                (status, result, attempts, error, now, outbox_id),
            )
            return self._outbox_row(
                db.execute("SELECT * FROM outbox WHERE id=?", (outbox_id,)).fetchone()
            )

    def pending_outbox(self, module: str | None = None) -> list[dict[str, Any]]:
        with self._outbox_conn() as db:
            if module:
                fetched = db.execute(
                    "SELECT * FROM outbox WHERE status=? AND module=? ORDER BY id",
                    (OUTBOX_PENDING, module),
                ).fetchall()
            else:
                fetched = db.execute(
                    "SELECT * FROM outbox WHERE status=? ORDER BY id",
                    (OUTBOX_PENDING,),
                ).fetchall()
            return [self._outbox_row(row) for row in fetched]

    def list_outbox(self, limit: int = 100) -> list[dict[str, Any]]:
        with self._outbox_conn() as db:
            fetched = db.execute(
                "SELECT * FROM outbox ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
            return [self._outbox_row(row) for row in fetched]

    @staticmethod
    def _outbox_row(row: tuple) -> dict[str, Any]:
        return {
            "id": row[0],
            "module": row[1],
            "ref_id": row[2],
            "action": row[3],
            "idempotency_key": row[4],
            "status": row[5],
            "request_payload": json.loads(row[6]) if row[6] else None,
            "result": json.loads(row[7]) if row[7] else None,
            "attempts": row[8],
            "last_error": row[9],
            "created_at": row[10],
            "updated_at": row[11],
        }


store = Store()
