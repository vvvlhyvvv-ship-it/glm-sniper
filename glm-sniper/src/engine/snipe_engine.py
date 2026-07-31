"""
抢购主引擎 — 单路优先，并发可选

流程:
1. 进入高频探测循环（100-150ms 间隔）
2. 探测到可购买 → 默认单路 pre_order → submit
3. 并发模式需服务端幂等确认后开启

v2.2 核心:
- 默认单路 submit（最稳）
- 并发需 server_idempotency_confirmed=true
- 错峰间隔不反检测，仅容错（resilient）或追求性能（performance）
"""
import time
import uuid
import random
import asyncio
from dataclasses import dataclass, field
from typing import Optional, TYPE_CHECKING

from loguru import logger

from src.api.client import TimeoutStage
from src.api.inventory import InventoryProbe, ProbeStrategy, ProbeResult
from src.api.order import OrderApi
from src.time_sync import get_time_sync

if TYPE_CHECKING:
    from src.api.client import ApiClient
    from src.config import AppConfig


@dataclass
class OrderResult:
    success: bool
    pay_url: Optional[str] = None
    order_id: Optional[str] = None
    total_ms: int = 0
    error: str = ""
    source: str = "api"  # api / fallback_ui


class SnipeEngine:
    """抢购主引擎

    Usage:
        engine = SnipeEngine(config, client, inventory, order_api)
        result = await engine.run(target_time_ms)
    """

    def __init__(self, config: "AppConfig", client: "ApiClient",
                 inventory: InventoryProbe, order_api: OrderApi):
        self.config = config
        self.client = client
        self.inventory = inventory
        self.order = order_api
        self.time_sync = get_time_sync()

        # 并发模式需抓包确认幂等后才允许开启
        self._concurrency_allowed = config.engine.server_idempotency_confirmed and \
                                    config.engine.concurrency > 1

    async def run(self, target_time_ms: int) -> OrderResult:
        """主入口：监控 + 抢购"""
        t_start = time.time() * 1000
        window_ms = self.config.polling.max_poll_after_target * 1000

        logger.info(f"开始高频探测，目标时间={target_time_ms}, "
                    f"策略={self.config.engine.probe_strategy}, "
                    f"并发={'允许' if self._concurrency_allowed else '禁止（单路）'}")

        probe_count = 0
        last_log_time = time.time()

        # 用裸 time.time()（与 target_ms 同系——都是系统时钟）
        while time.time() * 1000 < target_time_ms + window_ms:
            # 探测库存
            result = await self.inventory.check(self.client, self.config.target.plan)
            probe_count += 1
            local_now = int(time.time() * 1000 + self.time_sync.ntp_offset_ms)
            server_now = self.time_sync.now_server_ms()

            if result.available:
                total_ms = int(time.time() * 1000 - t_start)
                logger.info(f"🔥 命中！server_now={server_now}, latency={result.latency_ms}ms, "
                           f"total={total_ms}ms, strategy={self.inventory.strategy.value}")
                if result.order_id:
                    return await self._submit_with_order_id(result.order_id, total_ms)
                else:
                    return await self._full_flow(self.config.target.plan, total_ms)

            # 每秒打印一次探测状态，首次探测也打印
            now = time.time()
            if probe_count == 1 or now - last_log_time >= 1.0:
                logger.info(f"探测中… 次数={probe_count} server_now={server_now} "
                           f"延迟={result.latency_ms}ms 可用=False")
                last_log_time = now

            await asyncio.sleep(self._jittered_interval())

        logger.warning(f"窗口结束，未命中（local_now={int(time.time() * 1000 + self.time_sync.ntp_offset_ms)} "
                      f"server_now={self.time_sync.now_server_ms()})")
        return OrderResult(success=False, error="窗口结束未命中",
                          total_ms=int(time.time() * 1000 - t_start))

    # ================================================================
    # 下单流程
    # ================================================================

    async def _full_flow(self, plan: str, total_ms: int) -> OrderResult:
        """完整下单流程: pre_order → submit（单路默认）"""
        try:
            order_id = await self.order.pre_order(self.client, plan)
            return await self._do_submit(order_id, total_ms)

        except Exception as e:
            logger.error(f"pre_order 失败: {e}")
            return OrderResult(success=False, error=str(e), total_ms=total_ms)

    async def _submit_with_order_id(self, order_id: str, total_ms: int) -> OrderResult:
        """已有 order_id，直接 submit"""
        return await self._do_submit(order_id, total_ms)

    async def _do_submit(self, order_id: str, total_ms: int) -> OrderResult:
        """提交订单 — 默认单路，确认幂等后可并发"""

        if not self._concurrency_allowed:
            # 单路
            return await self._submit_single(order_id, total_ms)
        else:
            # 并发（需服务端幂等已确认）
            return await self._submit_concurrent(order_id, total_ms)

    async def _submit_single(self, order_id: str, total_ms: int) -> OrderResult:
        """单路 submit"""
        try:
            key = self.order.make_idempotency_key(order_id)
            data = await self.order.submit(self.client, order_id, key)

            pay_url = data.get("pay_url") or data.get("data", {}).get("pay_url", "")
            logger.info(f"单路 submit 成功 pay_url={pay_url}")

            return OrderResult(
                success=True,
                pay_url=pay_url,
                order_id=order_id,
                total_ms=total_ms,
                source="api",
            )
        except Exception as e:
            logger.error(f"单路 submit 失败: {e}")
            return OrderResult(success=False, error=str(e), total_ms=total_ms)

    async def _submit_concurrent(self, order_id: str, total_ms: int) -> OrderResult:
        """可选并发模式（前置: 服务端幂等已确认）

        并发的价值（非反检测）:
        1. 避免单路请求偶发失败（网络抖动/限流）
        2. 第 1 路失败时第 2 路快速跟进

        ⚠️ 所有路共用同一个 idempotency_key（绑定 order_id）
        ⚠️ 取消只取消 Python 侧等待，服务器靠幂等保证不重复执行
        """
        if not self._concurrency_allowed:
            logger.warning("服务端幂等未确认，降级为单路")
            return await self._submit_single(order_id, total_ms)

        key = self.order.make_idempotency_key(order_id)

        tasks = []
        for i in range(self.config.engine.concurrency):
            if i > 0:
                stagger = self._stagger_interval()
                if stagger > 0:
                    await asyncio.sleep(stagger)

            tasks.append(
                asyncio.create_task(self._submit_one(order_id, key))
            )

        done, pending = await asyncio.wait(
            tasks, return_when=asyncio.FIRST_COMPLETED
        )

        # 取消未完成的
        for p in pending:
            p.cancel()

        # 取第一个成功的结果
        for task in done:
            try:
                result = task.result()
                if result and result.success:
                    result.total_ms = total_ms
                    return result
            except Exception:
                continue

        # 全部失败
        logger.error("并发 submit 全部失败")
        return OrderResult(success=False, error="并发提交全部失败", total_ms=total_ms)

    async def _submit_one(self, order_id: str, key: str) -> Optional[OrderResult]:
        """单次 submit 尝试"""
        try:
            data = await self.order.submit(self.client, order_id, key)
            pay_url = data.get("pay_url") or data.get("data", {}).get("pay_url", "")
            return OrderResult(success=True, pay_url=pay_url, order_id=order_id, source="api")
        except Exception as e:
            logger.warning(f"并发路 submit 失败: {e}")
            return None

    # ================================================================
    # 辅助方法
    # ================================================================

    def _jittered_interval(self) -> float:
        """轮询间隔 + 随机抖动"""
        base = self.config.polling.high_freq_interval / 1000  # 秒
        jitter = self.config.polling.jitter_percent / 100
        return base * (1 + random.uniform(-jitter, jitter))

    def _stagger_interval(self) -> float:
        """错峰间隔

        performance: 0ms（同时并发）
        resilient:   150ms ±30%（容错跟进）
        """
        mode = self.config.engine.stagger_mode
        if mode == "performance":
            return 0.0
        else:
            base = 0.15  # 150ms
            return base * (1 + random.uniform(-0.3, 0.3))
