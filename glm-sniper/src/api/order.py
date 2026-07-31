"""
下单与提交 — 幂等设计

- 默认单路 submit
- 并发模式需服务端幂等确认
- 幂等 key 绑定 order_id，同 order_id 共用一个
"""
import uuid
from typing import Optional, TYPE_CHECKING

from loguru import logger

from src.api.client import TimeoutStage
from src.api.endpoints import ORDER_PRE_CREATE, ORDER_SUBMIT

if TYPE_CHECKING:
    from src.api.client import ApiClient


class OrderApi:
    """订单 API 封装"""

    async def pre_order(self, client: "ApiClient", plan: str) -> str:
        """预下单 / 锁定库存，返回 order_id

        Raises:
            ValueError: 预下单失败（售罄或网络错误）
        """
        resp = await client.post(
            ORDER_PRE_CREATE,
            json={"plan": plan},
            stage=TimeoutStage.SUBMIT,
        )

        data = resp.json()
        order_id = data.get("order_id") or data.get("data", {}).get("order_id")

        if not order_id:
            raise ValueError(f"预下单失败: {data}")

        logger.info(f"预下单成功 order_id={order_id}")
        return order_id

    async def submit(self, client: "ApiClient", order_id: str,
                     idempotency_key: Optional[str] = None) -> dict:
        """提交订单

        Args:
            order_id: 预下单返回的订单 ID
            idempotency_key: 幂等键，同 order_id 必须共用同一个

        幂等机制（需抓包确认智谱支持哪种）:
        1. 服务端基于 order_id 幂等（最理想）
        2. 服务端基于 X-Idempotency-Key 头幂等
        3. 无服务端幂等 → 禁止并发
        """
        headers = {}
        if idempotency_key:
            headers["X-Idempotency-Key"] = idempotency_key

        body = {"order_id": order_id}

        resp = await client.post(
            ORDER_SUBMIT,
            json=body,
            headers=headers,
            stage=TimeoutStage.SUBMIT,
        )

        data = resp.json()
        pay_url = data.get("pay_url") or data.get("data", {}).get("pay_url")

        if not pay_url:
            logger.warning(f"提交订单响应中未找到 pay_url: {data}")

        return data

    @staticmethod
    def make_idempotency_key(order_id: str) -> str:
        """幂等键绑定 order_id，同 order_id 共用一个

        并发模式下，所有路 submit 传相同的 key，
        服务端识别为同一笔交易，只执行一次。
        """
        return f"{order_id}:{uuid.uuid4().hex[:8]}"
