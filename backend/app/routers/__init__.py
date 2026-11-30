"""业务路由汇总：outbox 固定路径先注册，资源动态路由随后注册。"""
from __future__ import annotations

from app.routers import outbox, resource

# outbox 必须排在 resource 前面，否则固定路径会被 /{module}/{entry_id} 抢先匹配。
ROUTERS = [outbox, resource]
