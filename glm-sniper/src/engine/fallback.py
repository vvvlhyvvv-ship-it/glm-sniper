"""
UI 兜底层 — patchright DOM 操作

仅当 API 层连续失败 N 次后激活。
v2.2 明确:
1. 兜底页面预加载时复用登录浏览器的 context（Cookie 同源）
2. 兜底激活时先验证浏览器 Cookie，失效则提示重新扫码
3. DOM 操作加贝塞尔鼠标轨迹 + 抖动
"""
import time
import asyncio
import random
import asyncio
from typing import Optional, TYPE_CHECKING

from loguru import logger

from src.engine.snipe_engine import OrderResult

if TYPE_CHECKING:
    from src.login.browser import BrowserManager
    from src.login.login_manager import LoginManager
    from src.config import AppConfig


class FallbackUI:
    """UI 兜底层"""

    def __init__(self, browser_manager: "BrowserManager",
                 login_manager: "LoginManager",
                 config: "AppConfig"):
        self.bm = browser_manager
        self.login = login_manager
        self.config = config
        self._page = None
        self._warmed_up = False

    async def warmup(self, target_url: str):
        """在 IDLE_WAIT 阶段预热（复用登录 context）"""
        if not self.bm._context:
            logger.warning("浏览器未就绪，跳过兜底预热")
            return

        self._page = await self.bm.new_page()
        await self._page.goto(target_url, wait_until="domcontentloaded")
        self._warmed_up = True
        logger.info("UI 兜底页面预热完成（复用登录 Cookie）")

    async def execute(self) -> OrderResult:
        """激活兜底

        流程:
        1. 检查预热页面 Cookie 是否有效
        2. 有效 → DOM 操作
        3. 无效 → 弹出扫码界面 → 重新操作
        """
        t_start = time.time() * 1000
        target_url = self.config.target.page_url

        if not self._warmed_up or not self._page:
            await self.warmup(target_url)

        # 验证 Cookie
        if await self._is_on_login_page():
            logger.warning("兜底页面 Cookie 已失效，需重新扫码")
            # 通知 + 等扫码
            await self._wait_for_relogin(timeout=60)

        # 重新导航确保在正确页面
        try:
            await self._page.goto(target_url, wait_until="domcontentloaded")
        except Exception:
            pass

        # DOM 操作
        try:
            await self._click_buy_button()
            await self._submit_order_via_dom()

            total_ms = int(time.time() * 1000 - t_start)
            return OrderResult(
                success=True,
                source="fallback_ui",
                total_ms=total_ms,
            )
        except Exception as e:
            total_ms = int(time.time() * 1000 - t_start)
            return OrderResult(
                success=False,
                error=str(e),
                source="fallback_ui",
                total_ms=total_ms,
            )

    async def _is_on_login_page(self) -> bool:
        """检查当前是否在登录页"""
        try:
            if not self._page:
                return True
            url = self._page.url
            return "login" in url.lower()
        except Exception:
            return True

    async def _wait_for_relogin(self, timeout: int):
        """等待用户重新扫码"""
        logger.info("等待重新扫码登录...")
        await self.login.wechat_scan_login(timeout=timeout)

    async def is_congested(self) -> bool:
        """检测是否处于"抢购人数过多"拥堵状态"""
        text = getattr(self, '_last_button_text', '')
        return any(kw in text for kw in ("抢购人数过多", "请刷新再试", "拥挤", "排队"))

    async def vue_bypass_trigger(self) -> bool:
        """Vue 绕行：直接调用 gotoPayFn 弹出支付框

        自动重试 3 次（等 Vue 组件挂载），搜索所有 DOM 元素而非仅父链
        """
        if not self._page:
            return False

        # 全局搜索 PayComponent（支付组件），直接弹出支付框+验证码
        js_search = """() => {
            const all = document.querySelectorAll('*');
            let diag = [];
            for (const el of all) {
                try {
                    const v = el.__vue__;
                    if (!v) continue;
                    const name = v.$options?.name || '';
                    if (name === 'PayComponent') {
                        // 有 cardData + payPreviewFn → 直接设数据 + 弹框
                        if (v.cardData && v.cardData.productId && v.payPreviewFn) {
                            v.captchaVerified = false;
                            v.isServerBusy = false;
                            v.isSoldOut = false;
                            v.payDialogVisible = true;
                            // 打开验证码
                            if (v.openVerifyCaptcha) v.openVerifyCaptcha();
                            return {ok: true, productId: v.cardData.productId};
                        }
                        return {ok: false, error: 'PayComponent存在但cardData/payPreviewFn缺失'};
                    }
                    if (name === 'PackageCard' && v.allCardDataList && v.gotoPayFn) {
                        const lite = v.allCardDataList.find(c => c.type === 'lite');
                        if (lite) {
                            ['disabled','soldOut','forbidden'].forEach(k => { lite[k] = false; });
                            lite.canPurchase = true;
                            v.gotoPayFn(lite);
                            return {ok: true, productId: lite.productId};
                        }
                    }
                } catch(e) {}
            }
            return {ok: false, error: '未找到PayComponent/PackageCard组件'};
        }"""

        for attempt in range(3):
            try:
                result = await self._page.evaluate(js_search)
                if result.get("ok"):
                    logger.info(f"Vue绕行成功（尝试{attempt+1}次）！productId={result.get('productId')}")
                    return True
                if attempt == 2 and result.get("diag"):
                    logger.warning(f"Vue组件诊断: {result['diag']}")
                if attempt < 2:
                    await asyncio.sleep(0.5)  # 等 Vue 挂载
            except Exception as e:
                logger.error(f"Vue绕行异常(attempt {attempt+1}): {e}")

        logger.warning(f"Vue绕行失败（3次尝试均未找到组件）")
        return False

    async def check_buy_button(self) -> bool:
        """检查购买按钮是否可用 + 诊断信息"""
        if not self._page:
            return False

        try:
            url = self._page.url
            state = await self._page.evaluate("""() => {
                const b = document.querySelector('button.buy-btn');
                if (!b) return {found: false};
                return {
                    found: true,
                    disabled: b.disabled,
                    text: (b.textContent || '').trim(),
                    classes: b.className || ''
                };
            }""")
            if not state.get("found"):
                self._last_diag = f"按钮不存在 (url={url[:60]})"
                return False
            if state["disabled"] or "is-disabled" in state.get("classes", ""):
                self._last_diag = f"按钮disabled: text='{state['text']}' classes='{state.get('classes','')[:60]}'"
                self._last_button_text = state["text"]
                return False
            logger.info(f"按钮可用: text={state['text']}")
            return True
        except Exception as e:
            self._last_diag = f"evaluate异常: {e}"
            return False

    async def probe_and_buy(self) -> OrderResult:
        """🆕 DOM 探测 + 点击购买（主路径，不依赖 API）

        - 检查购买按钮是否可用
        - 可用 → 点击 → 提交流程
        - 不可用 → 返回失败
        """
        t_start = time.time() * 1000

        if not self._page or not self._warmed_up:
            return OrderResult(success=False, error="浏览器页面未就绪", source="fallback_ui")

        # 1. 检查购买按钮
        if not await self.check_buy_button():
            return OrderResult(success=False, error="按钮不可用", source="fallback_ui")

        # 2. 点击购买
        try:
            await self._click_buy_button()

            # 3. 等待订单页加载完成，再提交
            await self._submit_order_via_dom()

            total_ms = int(time.time() * 1000 - t_start)
            return OrderResult(success=True, source="fallback_ui", total_ms=total_ms)
        except Exception as e:
            total_ms = int(time.time() * 1000 - t_start)
            return OrderResult(success=False, error=str(e), source="fallback_ui", total_ms=total_ms)

    async def _click_buy_button(self):
        """点击购买按钮（智谱真实选择器已通过 F12 确认）"""
        selectors = [
            "button.buy-btn",
            ".buy-btn:not(.is-disabled)",
            "button:has-text('立即购买')",
            "button:has-text('立即开通')",
        ]

        for selector in selectors:
            try:
                btn = await self._page.wait_for_selector(selector, timeout=2000)
                if btn and await btn.is_visible() and await btn.is_enabled():
                    # 模拟鼠标移动（贝塞尔曲线）
                    await self._human_click(btn)
                    logger.info(f"点击购买按钮: {selector}")
                    return
            except Exception:
                continue

        raise Exception("未找到购买按钮")

    async def _submit_order_via_dom(self):
        """通过 DOM 提交订单（wait_for_selector 自动等待按钮出现，无需 sleep）"""
        selectors = [
            "button:has-text('提交订单')",
            "button:has-text('确认支付')",
            "button:has-text('立即支付')",
            ".submit-btn",
            "[data-action='submit']",
            "text=提交订单",
        ]

        for selector in selectors:
            try:
                btn = await self._page.wait_for_selector(selector, timeout=2000)
                if btn and await btn.is_visible() and await btn.is_enabled():
                    await self._human_click(btn)
                    logger.info(f"点击提交按钮: {selector}")
                    return
            except Exception:
                continue

        raise Exception("未找到提交按钮")

    async def _human_click(self, element):
        """模拟人类点击：贝塞尔移动 + 点击前微小抖动"""
        try:
            box = await element.bounding_box()
            if not box:
                await element.click()
                return

            # 目标位置（元素中心 + 微小偏移）
            target_x = box["x"] + box["width"] / 2 + random.uniform(-5, 5)
            target_y = box["y"] + box["height"] / 2 + random.uniform(-3, 3)

            # 从随机位置开始
            viewport = self._page.viewport_size or {"width": 1920, "height": 1080}
            start_x = random.uniform(100, viewport["width"] - 100)
            start_y = random.uniform(100, viewport["height"] - 100)

            # 贝塞尔曲线移动
            steps = random.randint(5, 10)
            for i in range(steps + 1):
                t = i / steps
                cp_x = random.uniform(min(start_x, target_x), max(start_x, target_x))
                cp_y = random.uniform(min(start_y, target_y), max(start_y, target_y))

                # 二次贝塞尔
                x = (1 - t) ** 2 * start_x + 2 * (1 - t) * t * cp_x + t ** 2 * target_x
                y = (1 - t) ** 2 * start_y + 2 * (1 - t) * t * cp_y + t ** 2 * target_y

                await self._page.mouse.move(x, y)
                await asyncio.sleep(random.uniform(0.01, 0.05))

            # 点击前微小抖动
            await asyncio.sleep(random.uniform(0.03, 0.08))
            await self._page.mouse.click(target_x, target_y)

        except Exception:
            # 兜底：直接 click
            await element.click()
