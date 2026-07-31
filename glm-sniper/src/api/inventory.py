"""
库存探测 — 支持 dedicated（独立接口）和 pre_order（预下单即探测）两种策略

默认 DEDICATED（保守），抓包确认 pre_order 语义后可切换 PRE_ORDER_LEAK
"""
import time
import asyncio
from enum import Enum
from dataclasses import dataclass, field
from typing import Optional, TYPE_CHECKING

from loguru import logger

from src.api.client import TimeoutStage
from src.api.endpoints import PLAN_STOCK, ORDER_PRE_CREATE
from src.time_sync import get_time_sync

if TYPE_CHECKING:
    from src.api.client import ApiClient


class ProbeStrategy(Enum):
    DEDICATED_API = "dedicated"       # 默认: 独立库存接口探测
    PRE_ORDER_LEAK = "pre_order"      # 预下单即探测（需抓包确认语义后切换）


@dataclass
class ProbeResult:
    available: bool
    order_id: Optional[str] = None    # PRE_ORDER_LEAK 命中时直接返回
    raw: Optional[dict] = None
    server_time_ms: int = 0
    latency_ms: int = 0


class InventoryProbe:
    """库存探测器

    两种策略:
    - DEDICATED_API: 用独立库存接口 GET /api/v1/plan/stock?plan=lite
    - PRE_ORDER_LEAK: 用预下单接口 POST /api/v1/order/precreate 试探
      （命中时直接返回 order_id，省一次往返 ~50ms）

    ⚠️ PRE_ORDER_LEAK 前置条件（抓包确认）:
    1. pre_order 在售罄时不创建订单
    2. pre_order 在可购买时返回 order_id 且锁定库存
    3. 高频调用不会触发风控
    """

    def __init__(self, strategy: ProbeStrategy = ProbeStrategy.DEDICATED_API):
        self.strategy = strategy

    async def check(self, client: "ApiClient", plan: str) -> ProbeResult:
        """探测库存状态"""
        if self.strategy == ProbeStrategy.PRE_ORDER_LEAK:
            return await self._probe_via_pre_order(client, plan)
        else:
            return await self._probe_via_dedicated(client, plan)

    async def _probe_via_dedicated(self, client: "ApiClient", plan: str) -> ProbeResult:
        """库存探测 — 当前禁用（无确认的库存API端点）"""
        if PLAN_STOCK is None:
            return ProbeResult(available=False, latency_ms=0)

        from src.api.endpoints import PLAN_TO_PRODUCT_ID
        product_id = PLAN_TO_PRODUCT_ID.get(plan, f"product-{plan}")

        t_send = time.time() * 1000
        try:
            resp = await client.get(
                f"{PLAN_STOCK}?productId={product_id}",
                stage=TimeoutStage.HIGH_FREQ,
            )
        except Exception as e:
            logger.debug(f"库存探测失败: {e}")
            return ProbeResult(available=False, latency_ms=int(time.time() * 1000 - t_send))

        t_recv = time.time() * 1000
        latency = int(t_recv - t_send)

        try:
            await get_time_sync().feed_from_response(t_send, t_recv, resp)
        except Exception:
            pass

        try:
            data = resp.json()
            # 智谱实际响应结构（待确认）: code/data/tokenMagnitude 等
            # 可能包含库存相关字段
            available = (
                resp.status_code == 200
                and data.get("code") in (0, 200, None)
                and not data.get("soldOut", False)
            )
        except Exception:
            data = {}
            available = resp.status_code == 200

        return ProbeResult(
            available=available,
            raw=data,
            latency_ms=latency,
        )

    async def _probe_via_pre_order(self, client: "ApiClient", plan: str) -> ProbeResult:
        """预下单即探测（PRE_ORDER_LEAK 模式）

        ⚠️ 需抓包确认 pre_order 语义后才启用:
        - 售罄时返回错误码，不创建订单
        - 可购买时返回 order_id 且锁定库存
        """
        t_send = time.time() * 1000
        try:
            resp = await client.post(
                ORDER_PRE_CREATE,
                json={"plan": plan},
                stage=TimeoutStage.HIGH_FREQ,
            )
        except Exception as e:
            logger.debug(f"PRE_ORDER_LEAK 探测失败: {e}")
            return ProbeResult(available=False, latency_ms=int(time.time() * 1000 - t_send))

        t_recv = time.time() * 1000
        latency = int(t_recv - t_send)

        # EMA 校准
        try:
            await get_time_sync().feed_from_response(t_send, t_recv, resp)
        except Exception:
            pass

        try:
            data = resp.json()
        except Exception:
            data = {}

        order_id = data.get("order_id") or data.get("data", {}).get("order_id")
        available = resp.status_code == 200 and order_id is not None

        return ProbeResult(
            available=available,
            order_id=order_id if available else None,
            raw=data,
            latency_ms=latency,
        )
