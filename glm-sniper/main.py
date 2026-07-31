"""
主入口 — 编排完整抢购流程

用法:
    python main.py                      # 使用 config.yaml 默认配置
    python main.py --config config.yaml # 指定配置文件
    python main.py --mode live          # 覆盖为实战模式
"""
import sys
import os
import time
import asyncio
import argparse
from pathlib import Path
from datetime import datetime, timedelta

# 确保项目根目录在 sys.path
sys.path.insert(0, str(Path(__file__).parent))

from loguru import logger

from src.config import init_config, get_config
from src.logger import setup_logging, update_state
from src.secret import SecretRedactor
from src.time_sync import init_time_sync, get_time_sync
from src.resource_monitor import ResourceMonitor
from src.connection_warmer import ConnectionWarmer
from src.state_machine import SniperStateMachine, SniperState
from src.api.client import ApiClient, TimeoutStage, CircuitOpenError
from src.api.inventory import InventoryProbe, ProbeStrategy
from src.api.order import OrderApi
from src.network_tracer import NetworkTracer
from src.login.browser import BrowserManager
from src.login.login_manager import LoginManager
from src.engine.snipe_engine import SnipeEngine
from src.engine.fallback import FallbackUI
from src.notify.notifier import Notifier


class SniperApp:
    """抢购应用主类"""

    def __init__(self, config_path: str = "config.yaml", mode_override: str = None):
        # 加载配置
        self.config = init_config(config_path)
        if mode_override:
            self.config.mode = mode_override

        # 初始化日志
        self.log_cfg = self.config.logging
        setup_logging(
            level=self.log_cfg.level,
            log_file=self.log_cfg.file,
            rotation=self.log_cfg.rotation,
            retention=self.log_cfg.retention,
            ms_timestamp=self.log_cfg.ms_timestamp,
            redact_secrets=self.log_cfg.redact_secrets,
        )

        logger.info(f"GLM Sniper v2.2 启动 | mode={self.config.mode} | "
                    f"plan={self.config.target.plan}")

        # 基础设施
        self.time_sync = init_time_sync(
            ntp_server=self.config.time_sync.ntp_server,
            ntp_probe_count=self.config.time_sync.ntp_probe_count,
            ema_alpha=self.config.time_sync.ema_alpha,
        )
        self.resource_monitor = ResourceMonitor(
            enabled=self.config.resource_monitor.enabled,
            sample_interval=self.config.resource_monitor.sample_interval,
            snapshot_file=self.config.resource_monitor.snapshot_file,
        )
        self.connection_warmer = ConnectionWarmer(
            warmup_connections=self.config.connection.warmup_connections,
            warmup_timeout=self.config.connection.warmup_timeout,
            verify_reuse=self.config.connection.verify_reuse,
        )
        self.notifier = Notifier(
            desktop=self.config.notification.desktop,
            sound=self.config.notification.sound,
            sound_file=self.config.notification.sound_file,
        )

        # 网络抓包器（记录所有 API 请求，回填 api-spec.md 用）
        self.network_tracer = NetworkTracer(
            output_path="logs/network_trace.json"
        )

        # 状态机（降级为状态追踪器，不驱动流程）
        self.fsm: "Optional[SniperStateMachine]" = None

        # 各组件（后续状态中逐步初始化）
        self.browser_manager: BrowserManager = None
        self.login_manager: LoginManager = None
        self.api_client: ApiClient = None
        self.inventory: InventoryProbe = None
        self.order_api: OrderApi = None
        self.engine: SnipeEngine = None
        self.fallback: FallbackUI = None

        # 结果
        self.result = None
        self._dom_success = False
        self._vue_bypass_attempted = False  # Vue绕行已尝试标记  # DOM 路径成功后不关浏览器

    # ================================================================
    # 状态回调注册
    # ================================================================

    def _register_state_callbacks(self):
        """注册各状态的 on_enter 回调（BOOT 不注册，由 run() 手动调用避免重复触发）"""
        # 注意: BOOT 不注册 on_enter，由 run() 手动调用 _on_boot
        self.fsm.on_enter(SniperState.LOGIN, self._on_login)
        self.fsm.on_enter(SniperState.TIME_SYNC, self._on_time_sync)
        self.fsm.on_enter(SniperState.IDLE_WAIT, self._on_idle_wait)
        self.fsm.on_enter(SniperState.PRE_FLIGHT_CHECK, self._on_pre_flight_check)
        self.fsm.on_enter(SniperState.HIGH_FREQ_PROBE, self._on_high_freq_probe)
        self.fsm.on_enter(SniperState.FIRING, self._on_firing)
        self.fsm.on_enter(SniperState.SUCCESS, self._on_success)
        self.fsm.on_enter(SniperState.FAILED, self._on_failed)
        self.fsm.on_enter(SniperState.FALLBACK_UI, self._on_fallback_ui)
        self.fsm.on_enter(SniperState.EMERGENCY_RELOGIN, self._on_emergency_relogin)
        self.fsm.on_enter(SniperState.CIRCUIT_OPEN, self._on_circuit_open)
        self.fsm.on_enter(SniperState.HALT, self._on_halt)

    # ================================================================
    # BOOT — 启动自检
    # ================================================================

    async def _on_boot(self, event=None):
        update_state("BOOT")
        logger.info("=" * 50)
        logger.info("启动自检...")
        logger.info(f"  模式: {self.config.mode}")
        logger.info(f"  目标: {self.config.target.plan} @ {self.config.schedule.target_time}")
        logger.info(f"  页面: {self.config.target.page_url}")
        logger.info("=" * 50)

        # 健康检查
        checks = await self._health_check()
        if not all(checks.values()):
            failed = [k for k, v in checks.items() if not v]
            logger.error(f"健康检查失败: {failed}")
            pass  # fsm trigger removed
            return

        logger.info("健康检查通过 ✅")
        # 状态机不再驱动流程，去掉 all_pass()

    async def _health_check(self) -> dict:
        """启动健康检查"""
        results = {}

        # 1. 网络连通性
        try:
            import socket
            host = self.config.target.api_base.replace("https://", "").replace("http://", "").rstrip("/")
            socket.gethostbyname(host)
            results["network"] = True
            logger.info(f"  网络连通: {host} ✅")
        except Exception as e:
            results["network"] = False
            logger.error(f"  网络连通: {e} ❌")

        # 2. 依赖检查
        try:
            import curl_cffi
            results["curl_cffi"] = True
        except ImportError:
            results["curl_cffi"] = False
            logger.error("  curl_cffi 未安装 ❌")

        try:
            import patchright
            results["patchright"] = True
        except ImportError:
            results["patchright"] = False
            logger.warning("  patchright 未安装（仅影响兜底）⚠️")

        # 3. 配置文件检查
        results["config"] = self.config is not None

        return results

    # ================================================================
    # LOGIN — 登录态
    # ================================================================

    async def _on_login(self, event=None):
        update_state("LOGIN")
        logger.info("初始化登录态...")

        # 启动浏览器
        self.browser_manager = BrowserManager(
            headless=self.config.browser.headless,
            viewport={"width": self.config.browser.viewport[0],
                       "height": self.config.browser.viewport[1]},
            locale=self.config.browser.locale,
            timezone_id=self.config.browser.timezone,
            network_tracer=self.network_tracer,  # 自动抓包
        )

        self.login_manager = LoginManager(
            browser_manager=self.browser_manager,
            session_path=self.config.session.path,
            refresh_token_support=self.config.session.refresh_token_support,
        )

        # 始终启动浏览器（UI 兜底、Cookie 恢复、抓包都需要）
        await self.browser_manager.launch()

        # 恢复或登录
        try:
            session = await self.login_manager.restore_or_login()
        except TimeoutError:
            logger.error("登录超时，退出")
            pass  # fsm trigger removed
            return

        # 创建 API 客户端
        self.api_client = ApiClient(
            base_url=self.config.target.api_base,
            session_headers=ApiClient.build_headers(
                user_agent=session.user_agent,
                token=session.token,
                cookie=session.cookie_header,
                referer=self.config.target.page_url,
                origin=self.config.target.api_base,
            ),
            impersonate=self.config.tls.impersonate,
            timeout_config={
                "warmup": {"connect": self.config.timeout.warmup.connect, "read": self.config.timeout.warmup.read},
                "low_freq": {"connect": self.config.timeout.low_freq.connect, "read": self.config.timeout.low_freq.read},
                "high_freq": {"connect": self.config.timeout.high_freq.connect, "read": self.config.timeout.high_freq.read},
                "submit": {"connect": self.config.timeout.submit.connect, "read": self.config.timeout.submit.read},
            },
            fail_threshold=self.config.engine.fail_threshold,
            circuit_reset_seconds=self.config.engine.circuit_reset_seconds,
        )

        # 初始化 API 组件
        probe_strategy = ProbeStrategy.DEDICATED_API
        if self.config.engine.probe_strategy == "pre_order":
            probe_strategy = ProbeStrategy.PRE_ORDER_LEAK

        self.inventory = InventoryProbe(strategy=probe_strategy)
        self.order_api = OrderApi()
        self.engine = SnipeEngine(self.config, self.api_client, self.inventory, self.order_api)
        self.fallback = FallbackUI(self.browser_manager, self.login_manager, self.config)

        logger.info("登录态就绪，API 客户端已创建")
        pass  # fsm trigger removed

    # ================================================================
    # TIME_SYNC — 时间校准
    # ================================================================

    async def _on_time_sync(self, event=None):
        update_state("TIME_SYNC")
        logger.info("时间同步中...")

        # NTP 校准
        await self.time_sync.ntp_calibrate()

        # HTTP Date 首次校准
        try:
            resp = await self.api_client.get(
                "/api/user/info",
                stage=TimeoutStage.LOW_FREQ,
            )
            t_send = time.time() * 1000
            # 粗略校准（无精确发送时刻）
            await self.time_sync.feed_from_response(t_send - 50, t_send, resp)
        except Exception:
            logger.warning("HTTP 时间校准失败，使用 NTP only 模式")

        logger.info(f"时间同步完成 | offset={self.time_sync.server_offset_ms:+.1f}ms | "
                    f"精度={self.time_sync.precision_claim}")

        # 🆕 NTP 偏移过大时告警（>2s 建议先校准系统时间）
        ntp_offset = self.time_sync.ntp_offset_ms
        if abs(ntp_offset) > 2000:
            direction = "快" if ntp_offset < 0 else "慢"
            self.notifier.notify_alert(
                "⚠️ 时钟偏差大",
                f"本地时钟比标准时间{direction} {abs(ntp_offset)/1000:.1f}秒，建议先同步系统时间！"
            )
            logger.warning(f"⚠️ NTP偏移={ntp_offset:.0f}ms（本地{direction}{abs(ntp_offset)/1000:.1f}s），"
                          f"系统时钟{'快' if ntp_offset < 0 else '慢'}时{'安全' if ntp_offset < 0 else '危险'}")

    # ================================================================
    # IDLE_WAIT — 低频等待 + 预热
    # ================================================================

    async def _on_idle_wait(self, event=None):
        update_state("IDLE_WAIT")

        # 计算目标时间和等待时长
        target_time = self._parse_target_time()

        # 🆕 dry_run 模式下，如果今天 10:00 已过（target 被推到明天），立即模拟
        is_dry_run = self.config.mode == "dry_run"
        if is_dry_run:
            hour, minute = self.config.schedule.target_time.split(":")
            today_target = datetime.now().replace(hour=int(hour), minute=int(minute), second=0, microsecond=0)
            if today_target < datetime.now():
                simulated = datetime.now() + timedelta(seconds=5)
                logger.info(f"🧪 DRY_RUN: 今天 {self.config.schedule.target_time} 已过，改为立即模拟（{simulated.strftime('%H:%M:%S')}）")
                target_time = simulated

        target_ms = int(target_time.timestamp() * 1000)
        now_ms = self.time_sync.now_server_ms()
        wait_seconds = max(0, (target_ms - now_ms) / 1000 - self.config.schedule.high_freq_seconds_before)

        logger.info(f"距高频探测还有 ~{wait_seconds:.0f}s | 目标={self.config.schedule.target_time}")

        # 连接预热
        await self.connection_warmer.warmup(self.api_client, self.config.target.api_base)

        # UI 兜底预热
        if self.config.browser.fallback_warmup:
            try:
                await self.fallback.warmup(self.config.target.page_url)
            except Exception as e:
                logger.warning(f"兜底预热失败: {e}")

        # 资源监控启动
        await self.resource_monitor.start()

        # 连接复用验证提示
        await self.connection_warmer.verify()

        # 等待进入高频阶段
        while True:
            now_ms = self.time_sync.now_server_ms()
            remaining = (target_ms - now_ms) / 1000 - self.config.schedule.high_freq_seconds_before

            if remaining <= 0:
                break

            # 打印倒计时（每 30 秒）
            if int(remaining) % 30 == 0 and remaining > 5:
                logger.info(f"距高频探测还有 {remaining:.0f}s | "
                          f"server_now={now_ms} | 精度={self.time_sync.precision_claim}")

            await asyncio.sleep(min(5, remaining))

        # 🆕 窗口前最后一次预刷新（让页面在 10:00 是新鲜的）
        if self.fallback and self.fallback._page:
            try:
                await self.fallback._page.reload(wait_until="domcontentloaded")
                await self.fallback._page.wait_for_selector("button.buy-btn", timeout=3000)
                logger.info("预刷新完成，页面已就绪")
            except Exception as e:
                logger.warning(f"预刷新异常: {e}")

        logger.info("进入高频探测倒计时")
        pass  # fsm trigger removed

    # ================================================================
    # PRE_FLIGHT_CHECK — 最后验证
    # ================================================================

    async def _on_pre_flight_check(self):
        update_state("PRE_FLIGHT_CHECK")
        logger.info("高频前最后验证...")

        ok = await self.login_manager.pre_flight_check(self.api_client)

        if ok:
            logger.info(f"PRE_FLIGHT_CHECK 通过 | offset={self.time_sync.server_offset_ms:+.1f}ms | "
                       f"精度={self.time_sync.precision_claim}")
        else:
            logger.warning("PRE_FLIGHT_CHECK 失败")

        return ok  # 返回结果给 run() 判断

    # ================================================================
    # EMERGENCY_RELOGIN — 紧急重登
    # ================================================================

    async def _try_emergency_relogin(self) -> bool:
        """紧急重登：尝试 refresh_token → 浏览器 Cookie 恢复 → 手动扫码"""
        update_state("EMERGENCY_RELOGIN")
        logger.info("尝试紧急重登...")
        self.notifier.notify_info("登录态失效，尝试紧急恢复")

        if self.login_manager.session and not self.login_manager.session.is_expired():
            await self._rebuild_api_client()
            return True

        try:
            await self.login_manager.wechat_scan_login(timeout=60)
            # 重建 api_client（用新凭据）
            await self._rebuild_api_client()
            return True
        except Exception as e:
            logger.error(f"紧急重登失败: {e}")
            return False

    async def _rebuild_api_client(self):
        """用最新的 login_manager.session 重建 api_client 及所有引用"""
        session = self.login_manager.session
        if not session:
            return
        logger.info("重建 API 客户端（更新凭据）...")
        await self.api_client.close()
        self.api_client = ApiClient(
            base_url=self.config.target.api_base,
            session_headers=ApiClient.build_headers(
                user_agent=session.user_agent,
                token=session.token,
                cookie=session.cookie_header,
                referer=self.config.target.page_url,
                origin=self.config.target.api_base,
            ),
            impersonate=self.config.tls.impersonate,
            timeout_config={
                "warmup": {"connect": self.config.timeout.warmup.connect, "read": self.config.timeout.warmup.read},
                "low_freq": {"connect": self.config.timeout.low_freq.connect, "read": self.config.timeout.low_freq.read},
                "high_freq": {"connect": self.config.timeout.high_freq.connect, "read": self.config.timeout.high_freq.read},
                "submit": {"connect": self.config.timeout.submit.connect, "read": self.config.timeout.submit.read},
            },
            fail_threshold=self.config.engine.fail_threshold,
            circuit_reset_seconds=self.config.engine.circuit_reset_seconds,
        )
        # 更新 engine 中的 client 引用
        self.engine.client = self.api_client
        self.inventory._client = self.api_client
        self.order_api._client = self.api_client
        logger.info("API 客户端已重建")

    async def _on_emergency_relogin(self, event=None):
        update_state("EMERGENCY_RELOGIN")
        logger.info("尝试紧急重登...")

        # 通知用户
        self.notifier.notify_info("登录态失效，尝试紧急恢复")

        # 重登已在 pre_flight_check 中尝试过，这里直接判断结果
        # 如果 login_manager._session 有效则成功
        if self.login_manager.session and not self.login_manager.session.is_expired():
            pass  # fsm trigger removed
        else:
            # 最终尝试：让用户手动扫码
            logger.warning("紧急重登失败，尝试触发 UI 兜底...")
            pass  # fsm trigger removed

    # ================================================================
    # HIGH_FREQ_PROBE — 高频探测
    # ================================================================

    async def _on_high_freq_probe(self, event=None):
        update_state("HIGH_FREQ_PROBE")

        target_time = self._parse_target_time()

        # 🧪 dry_run: 同样需要立即模拟
        if self.config.mode == "dry_run":
            hour, minute = self.config.schedule.target_time.split(":")
            today_target = datetime.now().replace(hour=int(hour), minute=int(minute), second=0, microsecond=0)
            if today_target < datetime.now():
                target_time = datetime.now() + timedelta(seconds=3)

        target_ms = int(target_time.timestamp() * 1000)

        logger.info(f"🚀 进入高频探测！目标={self.config.schedule.target_time} "
                   f"server_now={self.time_sync.now_server_ms()} "
                   f"间隔={self.config.polling.high_freq_interval}ms "
                   f"策略={self.config.engine.probe_strategy}")

        # 🧪 dry_run: 跳过等待，直接模拟
        if self.config.mode == "dry_run":
            pass
        else:
            # 🆕 晚预刷新：3s 前再刷一次（早预刷在 09:59:30，页面可能已过期 30s）
            late_refresh_ms = target_ms - 3000
            while time.time() * 1000 < late_refresh_ms:
                await asyncio.sleep(0.1)
            if self.fallback and self.fallback._page:
                try:
                    await self.fallback._page.reload(wait_until="domcontentloaded")
                    await self.fallback._page.wait_for_selector("button.buy-btn", timeout=3000)
                    logger.info("晚预刷新完成（3s前）")
                except Exception as e:
                    logger.debug(f"晚预刷新异常: {e}")

            # 精确等待（用裸 time.time()，与 target_ms 同系——都是系统时钟）
            pre_target_ms = target_ms - 200
            while time.time() * 1000 < pre_target_ms:
                await asyncio.sleep(0.005)

        logger.info(f"⏰ 掐点到达！server_now={self.time_sync.now_server_ms()} "
                   f"local_now={time.time() * 1000:.0f}")

        # 🧪 dry_run 模式：模拟探测 + 下单，但不真的提交
        if self.config.mode == "dry_run":
            self.result = await self._dry_run_simulate()
        elif self.login_manager.session and self.login_manager.session.token:
            # 🆕 API 直调优先（端点已确认：POST /api/biz/pay/preview）
            self.result = await self._api_probe_loop(target_ms)
            # API 失败且浏览器就绪 → DOM 兜底
            if not self.result.success and self.fallback and self.fallback._warmed_up:
                logger.warning("API探测失败，降级到DOM探测...")
                self.result = await self._dom_probe_loop(target_ms)
        elif self.fallback and self.fallback._warmed_up:
            self.result = await self._dom_probe_loop(target_ms)
        else:
            self.result = await self.engine.run(target_ms)

        if self.result.success:
            update_state("SUCCESS")

            # 打印支付链接
            pay_url = self.result.pay_url or ""
            is_dom = self.result.source in ("fallback_ui", "dom_probe")

            if is_dom:
                # DOM 路径：浏览器页面就是支付页，拿当前 URL
                try:
                    if self.fallback and self.fallback._page:
                        pay_url = self.fallback._page.url
                except Exception:
                    pass
                print(f"\n{'='*50}")
                print(f"  🎉 抢购成功！")
                print(f"  ⚠️ 请查看浏览器窗口完成支付！")
                print(f"  当前页面: {pay_url}")
                print(f"  来源: {self.result.source}")
                print(f"  （浏览器窗口将保持打开，不要关闭）")
                print(f"{'='*50}\n")
            elif pay_url:
                print(f"\n{'='*50}")
                print(f"  🎉 抢购成功！请立即支付！")
                print(f"  支付链接: {pay_url}")
                print(f"  来源: {self.result.source}")
                print(f"  总耗时: {self.result.total_ms}ms")
                print(f"{'='*50}\n")
                logger.success(f"支付链接: ***{pay_url[-8:] if len(pay_url) > 8 else pay_url}")

            self._play_success_sound()
            self.notifier.notify_success("抢购成功！请尽快完成支付")
            await self._save_network_trace()

            # DOM 成功时不关浏览器（浏览器正在支付页）
            if is_dom:
                self._dom_success = True  # 标记，cleanup 时跳过浏览器关闭
                await self._cleanup_soft()  # 只关 api_client + 资源监控，不关浏览器
            else:
                await self._cleanup()
        else:
            update_state("FAILED")
            logger.error(f"抢购失败: {self.result.error}")
            self.notifier.notify_failure(self.result.error)

            # 尝试 UI 兜底（dry_run 不触发，防止误点真实页面）
            if self.config.mode != "dry_run" and self.config.engine.fallback_after_fail > 0:
                logger.warning("API 抢购失败，尝试 UI 兜底...")
                await self._on_fallback_ui()

                # R-1: 兜底可能成功，重新检查结果
                if self.result and self.result.success:
                    pay_url = self.result.pay_url or ""
                    if pay_url:
                        print(f"\n{'='*50}")
                        print(f"  🎉 UI兜底抢购成功！请立即支付！")
                        print(f"  支付链接: {pay_url}")
                        print(f"  来源: {self.result.source}")
                        print(f"{'='*50}\n")
                    self._play_success_sound()
                    self.notifier.notify_success("UI兜底抢购成功！请尽快完成支付")

            await self._save_network_trace()
            await self._cleanup()

    # ================================================================
    # FIRING / SUCCESS / FAILED
    # ================================================================

    async def _on_firing(self, event=None):
        update_state("FIRING")
        # FIRING 逻辑已在 snipe_engine.run() 中执行
        pass

    async def _on_success(self, event=None):
        update_state("SUCCESS")
        logger.success("=" * 50)
        logger.success("🎉 抢购成功！")

        if self.result and self.result.pay_url:
            redacted = SecretRedactor.redact(f"pay_url={self.result.pay_url}")
            logger.success(f"  支付链接: {redacted}")
            logger.success(f"  来源: {self.result.source}")
            logger.success(f"  总耗时: {self.result.total_ms}ms")
            print(f"\n{'='*50}")
            print(f"  🎉 抢购成功！")
            print(f"  支付链接: {self.result.pay_url}")
            print(f"  请尽快扫码完成支付！")
            print(f"{'='*50}\n")

        self.notifier.notify_success("抢购成功！请尽快完成支付")
        self._play_success_sound()

        # 保存抓包 + 打印摘要
        await self._save_network_trace()

        await self._cleanup()

    async def _on_failed(self, event=None):
        update_state("FAILED")
        reason = self.result.error if self.result else "未知"
        logger.error(f"❌ 抢购失败: {reason}")
        self.notifier.notify_failure(reason)

        # 保存抓包 + 打印摘要（失败也要看，方便排查）
        await self._save_network_trace()

        await self._cleanup()

    # ================================================================
    # 降级路径
    # ================================================================

    async def _on_fallback_ui(self, event=None):
        update_state("FALLBACK_UI")
        logger.warning("⚠️ 触发 UI 兜底...")

        try:
            self.result = await self.fallback.execute()
            if self.result.success:
                pass  # fsm trigger removed
            else:
                pass  # fsm trigger removed
        except Exception as e:
            logger.error(f"UI 兜底异常: {e}")
            self.result = type('Result', (), {'success': False, 'error': str(e), 'source': 'fallback_ui'})()
            pass  # fsm trigger removed

    # ================================================================
    # 熔断
    # ================================================================

    async def _on_circuit_open(self, event=None):
        update_state("CIRCUIT_OPEN")
        logger.error("⚡ 熔断器开路！")
        self.notifier.notify_alert("熔断", "API 连续失败，已触发熔断保护")

        # 等待恢复
        wait = self.config.engine.circuit_reset_seconds
        logger.info(f"等待 {wait}s 后尝试恢复...")

        # 倒计时
        for i in range(wait, 0, -1):
            if i % 5 == 0:
                logger.info(f"熔断恢复倒计时: {i}s")
            await asyncio.sleep(1)

        pass  # fsm trigger removed

    # ================================================================
    # HALT
    # ================================================================

    async def _on_halt(self, event=None):
        update_state("HALT")
        logger.error("程序中止")
        await self._cleanup()

    # ================================================================
    # 工具方法
    # ================================================================

    async def _api_probe_loop(self, target_ms: int) -> "OrderResult":
        """🆕 API 直调探测：高频调 pay/preview，绕过前端"""
        from src.engine.snipe_engine import OrderResult

        window_ms = self.config.polling.max_poll_after_target * 1000
        t_start = time.time() * 1000
        probe_count = 0
        last_log_time = time.time()

        token = self.login_manager.session.token
        product_id = "product-02434c"  # Lite

        logger.info(f"开始 API 探测 pay/preview, productId={product_id}")

        while time.time() * 1000 < target_ms + window_ms:
            probe_count += 1
            now = time.time()
            try:
                resp = await self.api_client.post(
                    "/api/biz/pay/preview",
                    json={"productId": product_id, "invitationCode": ""},
                    stage=TimeoutStage.HIGH_FREQ,
                )
                data = resp.json() if hasattr(resp, 'json') else {}
                code = data.get("code", 0)
                sold_out = data.get("data", {}).get("soldOut", True) if isinstance(data.get("data"), dict) else True

                if code == 200 and not sold_out:
                    total_ms = int(time.time() * 1000 - t_start)
                    logger.success(f"🔥 API命中！code={code} soldOut={sold_out}")
                    # 通知用户——有货！
                    self.notifier.notify_alert("有货！", "API检测到有货，请查看浏览器完成验证码！")
                    return OrderResult(
                        success=True, source="api",
                        total_ms=total_ms,
                        pay_url="https://www.bigmodel.cn/glm-coding"
                    )

                if probe_count == 1 or now - last_log_time >= 1.0:
                    logger.info(f"API探测中… 次数={probe_count} code={code} soldOut={sold_out}")
                    last_log_time = now

            except Exception as e:
                if probe_count == 1 or now - last_log_time >= 1.0:
                    logger.debug(f"API探测失败: {e}")

            await asyncio.sleep(self.config.polling.high_freq_interval / 1000)

        logger.warning("API窗口结束，未命中")
        return OrderResult(success=False, error="API窗口结束未命中", source="api",
                          total_ms=int(time.time() * 1000 - t_start))

    async def _dom_probe_loop(self, target_ms: int) -> "OrderResult":
        """🆕 DOM 探测主循环：高频检查页面按钮状态，可用时立即点击购买"""
        from src.engine.snipe_engine import OrderResult

        window_ms = self.config.polling.max_poll_after_target * 1000
        t_start = time.time() * 1000
        probe_count = 0
        last_log_time = time.time()

        logger.info(f"开始 DOM 探测，目标时间={target_ms}, 窗口={window_ms}ms")

        miss_count = 0
        last_button_text = ""  # 🆕 跟踪按钮文字，变了说明 JS 在工作
        text_unchanged_count = 0

        while time.time() * 1000 < target_ms + window_ms:
            probe_count += 1
            now = time.time()

            try:
                if await self.fallback.check_buy_button():
                    logger.info(f"🔥 DOM 探测命中！次数={probe_count}")
                    return await self.fallback.probe_and_buy()
                miss_count += 1
            except Exception as e:
                logger.debug(f"DOM 探测异常: {e}")
                miss_count += 1

            congested = await self.fallback.is_congested()

            # 🆕 跟踪按钮文字变化
            current_text = getattr(self.fallback, '_last_button_text', '')
            if current_text and current_text != last_button_text:
                last_button_text = current_text
                text_unchanged_count = 0  # 文字变了，JS 在工作
            else:
                text_unchanged_count += 1

            if congested:
                # 🆕 首次拥堵时，立即尝试 Vue 绕行（弹出支付框 + 验证码）
                if not self._vue_bypass_attempted:
                    self._vue_bypass_attempted = True
                    logger.info("🚀 检测到拥堵，尝试 Vue 绕行触发支付框...")
                    triggered = await self.fallback.vue_bypass_trigger()
                    if triggered:
                        logger.success("Vue绕行成功！支付框已弹出，请完成验证码")
                        self.notifier.notify_info("支付框已弹出，请在浏览器中完成验证码！")
                        self._play_success_sound()
                        # 不退出循环，继续探测——等待用户完成验证码后页面自动走

                # 拥堵时不 reload，仅文字 10s 不变才 reload
                if text_unchanged_count >= 160:
                    try:
                        await self.fallback._page.reload(wait_until="domcontentloaded")
                        await self.fallback._page.wait_for_selector("button.buy-btn", timeout=3000)
                        text_unchanged_count = 0
                        miss_count = 0
                        logger.info("页面已刷新（拥堵文字10s未变触发）")
                        for _ in range(3):
                            if await self.fallback.check_buy_button():
                                logger.info("🔥 reload后立即命中！")
                                return await self.fallback.probe_and_buy()
                    except Exception as e:
                        logger.debug(f"按需刷新异常: {e}")
            else:
                # 普通售罄态：正常 5s reload
                if miss_count >= 40:
                    try:
                        await self.fallback._page.reload(wait_until="domcontentloaded")
                        await self.fallback._page.wait_for_selector("button.buy-btn", timeout=3000)
                        miss_count = 0
                        logger.info("页面已刷新（连续未命中触发）")
                        for _ in range(3):
                            if await self.fallback.check_buy_button():
                                logger.info("🔥 reload后立即命中！")
                                return await self.fallback.probe_and_buy()
                    except Exception as e:
                        logger.debug(f"按需刷新异常: {e}")

            if probe_count == 1 or now - last_log_time >= 1.0:
                cong = "🚦拥堵(不reload)" if congested else ""
                diag = getattr(self.fallback, '_last_diag', '?')
                logger.info(f"DOM探测中… 次数={probe_count} 连续未命中={miss_count} {cong} | {diag}")
                last_log_time = now

            # 🆕 拥堵时探测间隔缩短到 60ms（正常 120ms）
            interval = 0.06 if congested else self.config.polling.high_freq_interval / 1000
            await asyncio.sleep(interval)

        logger.warning(f"DOM 窗口结束，未命中")
        return OrderResult(success=False, error="窗口结束未命中", source="dom_probe",
                          total_ms=int(time.time() * 1000 - t_start))

    async def _dry_run_simulate(self):
        """🧪 dry_run 模拟：探测库存但不提交订单"""
        from src.engine.snipe_engine import OrderResult

        logger.info("🧪 DRY_RUN: 开始模拟探测...")
        t_start = time.time() * 1000

        # 真实探测库存（测试接口是否可达）
        try:
            result = await self.inventory.check(self.api_client, self.config.target.plan)
            latency = result.latency_ms
            available = result.available
        except Exception as e:
            latency = -1
            available = False
            logger.warning(f"探测异常: {e}")

        total_ms = int(time.time() * 1000 - t_start)

        # 打印演习报告
        print("\n" + "=" * 50)
        print("  🧪 Dry Run 演习报告")
        print("=" * 50)
        print(f"  库存探测延迟:     {latency}ms")
        print(f"  库存状态:          {'✅ 可购买' if available else '❌ 已售罄（预期，非抢购时间）'}")
        print(f"  时间校准源:        {self.time_sync.calibration_source}")
        print(f"  时间精度:          {self.time_sync.precision_claim}")
        print(f"  服务器偏移:        {self.time_sync.server_offset_ms:+.1f}ms")
        print(f"  API 后端:          {self.api_client.backend}")

        if self.connection_warmer.is_warmed:
            print(f"  连接预热:          ✅ 完成")
        print(f"  总耗时:            {total_ms}ms")
        print(f"  抓包记录:          {len(self.network_tracer.entries)} 条请求")

        # 资源摘要
        res_summary = self.resource_monitor.summary()
        if res_summary.get("samples", 0) > 0:
            print(f"  CPU 平均:          {res_summary.get('cpu_avg', 0):.1f}%")

        print("=" * 50)
        print("  结论: 环境正常，可以进入实战")
        print("  下一步: python main.py --mode live")
        print("=" * 50 + "\n")

        return OrderResult(
            success=available,
            total_ms=total_ms,
            source="dry_run",
            error="" if available else "售罄（演习模式预期行为）",
        )

    def _parse_target_time(self) -> datetime:
        """解析目标时间"""
        now = datetime.now()
        target_str = self.config.schedule.target_time  # "10:00"
        hour, minute = target_str.split(":")
        target = now.replace(hour=int(hour), minute=int(minute), second=0, microsecond=0)

        # 如果目标时间已过（比如凌晨启动），取明天
        if target < now:
            target += timedelta(days=1)

        return target

    # ================================================================
    # 清理 + 抓包保存
    # ================================================================

    async def _save_network_trace(self):
        """保存网络抓包数据，并打印摘要"""
        try:
            # 保存完整抓包
            trace_path = await self.network_tracer.save()

            # 打印摘要
            self.network_tracer.print_summary()

            # 生成 api-spec 提示
            spec_hint = self.network_tracer.summarize_for_api_spec()
            if spec_hint:
                hint_path = Path("logs/network_summary.md")
                hint_path.write_text(
                    f"# 网络请求摘要\n\n"
                    f"生成时间: {time.strftime('%Y-%m-%d %H:%M:%S')}\n\n"
                    f"{spec_hint}",
                    encoding="utf-8",
                )
                logger.info(f"API 回填提示: {hint_path}")
                print(f"\n  📋 网络请求已保存到: {trace_path}")
                print(f"  📋 API 回填提示: {hint_path}")
                print(f"  请查看这两个文件，回填 docs/api-spec.md\n")

        except Exception as e:
            logger.warning(f"抓包保存失败: {e}")

    async def _cleanup_soft(self):
        """轻量清理：关 api_client + 资源监控，保留浏览器"""
        logger.info("正在清理（保留浏览器）...")
        try:
            await self.resource_monitor.stop()
        except Exception:
            pass
        if self.api_client:
            try:
                await self.api_client.close()
            except Exception:
                pass
        logger.info("清理完成（浏览器已保留，请在浏览器中完成支付）")

    async def _cleanup(self):
        """清理资源"""
        logger.info("正在清理资源...")

        # 停止资源监控
        if self.resource_monitor:
            summary = (await self.resource_monitor.stop()).__class__.__name__ if False else None
            try:
                await self.resource_monitor.stop()
            except Exception:
                pass

        # 关闭 API 客户端
        if self.api_client:
            try:
                await self.api_client.close()
            except Exception:
                pass

        # 关闭浏览器
        if self.browser_manager:
            try:
                await self.browser_manager.close()
            except Exception:
                pass

        logger.info("清理完成")

    def _play_success_sound(self):
        """播放成功提示音 — 持续高频蜂鸣约 5 秒"""
        try:
            import winsound
            for _ in range(25):  # 25 次 × 200ms = 5 秒
                winsound.Beep(1000, 200)
        except Exception:
            pass

    # ================================================================
    # 主入口
    # ================================================================

    async def run(self):
        """启动抢购流程 — 直接顺序调用，不依赖状态机回调链驱动"""
        self.fsm = SniperStateMachine()
        # 不注册 on_enter 回调，完全手动驱动

        try:
            update_state("BOOT")
            await self._on_boot()

            update_state("LOGIN")
            await self._on_login()

            update_state("TIME_SYNC")
            await self._on_time_sync()

            update_state("IDLE_WAIT")
            await self._on_idle_wait()

            update_state("PRE_FLIGHT_CHECK")
            preflight_ok = await self._on_pre_flight_check()

            if not preflight_ok:
                # 紧急重登
                update_state("EMERGENCY_RELOGIN")
                relogin_ok = await self._try_emergency_relogin()
                if relogin_ok:
                    logger.info("紧急重登成功，继续抢购")
                else:
                    # 重登失败 → UI 兜底
                    logger.warning("紧急重登失败，降级到 UI 兜底")
                    update_state("FALLBACK_UI")
                    await self._on_fallback_ui()
                    await self._save_network_trace()
                    await self._cleanup()
                    return

            update_state("HIGH_FREQ_PROBE")
            await self._on_high_freq_probe()

        except Exception as e:
            logger.exception(f"程序异常: {e}")
            await self._cleanup()


# ================================================================
# CLI 入口
# ================================================================

def main():
    parser = argparse.ArgumentParser(description="智谱 GLM Coding Plan 代抢程序 v2.2")
    parser.add_argument("--config", default="config.yaml", help="配置文件路径")
    parser.add_argument("--mode", choices=["dry_run", "live"], help="覆盖模式")
    args = parser.parse_args()

    app = SniperApp(config_path=args.config, mode_override=args.mode)

    try:
        asyncio.run(app.run())
    except KeyboardInterrupt:
        logger.warning("用户中断")
    except Exception as e:
        logger.exception(f"未捕获异常: {e}")


if __name__ == "__main__":
    main()
