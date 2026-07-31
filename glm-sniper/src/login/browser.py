"""
浏览器管理 — patchright（Playwright 反检测分支）

仅用于登录和 UI 兜底，不参与抢购。
"""
import asyncio
from typing import Optional, TYPE_CHECKING

from loguru import logger

if TYPE_CHECKING:
    from src.network_tracer import NetworkTracer

try:
    from patchright.async_api import async_playwright, Browser, BrowserContext, Page
except ImportError:
    logger.error("patchright 未安装！请执行: pip install patchright && patchright install chromium")
    raise


class BrowserManager:
    """patchright 浏览器管理

    职责:
    - 启动 Chromium（反检测配置）
    - 管理 BrowserContext（Cookie 隔离）
    - 提供新页面（自动附加网络抓包器）
    """

    def __init__(self, headless: bool = False, viewport: dict = None,
                 locale: str = "zh-CN", timezone_id: str = "Asia/Shanghai",
                 network_tracer: "NetworkTracer" = None):
        self.headless = headless
        self.viewport = viewport or {"width": 1920, "height": 1080}
        self.locale = locale
        self.timezone_id = timezone_id
        self.network_tracer = network_tracer  # 网络抓包器

        self._playwright = None
        self._browser: Optional[Browser] = None
        self._context: Optional[BrowserContext] = None

    async def launch(self):
        """启动浏览器"""
        logger.info("启动 patchright 浏览器...")
        self._playwright = await async_playwright().start()

        self._browser = await self._playwright.chromium.launch(
            headless=self.headless,
            args=[
                "--disable-blink-features=AutomationControlled",
                "--no-sandbox",
                "--disable-infobars",
                "--disable-dev-shm-usage",
            ],
        )

        self._context = await self._browser.new_context(
            viewport=self.viewport,
            locale=self.locale,
            timezone_id=self.timezone_id,
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36"
            ),
        )

        # 注入反检测脚本
        await self._context.add_init_script("""
            // 移除 webdriver 标记
            Object.defineProperty(navigator, 'webdriver', { get: () => false });
            // 伪造 chrome 对象
            window.chrome = { runtime: {} };
            // 伪造 permissions
            const originalQuery = window.navigator.permissions.query;
            window.navigator.permissions.query = (parameters) => (
                parameters.name === 'notifications' ?
                Promise.resolve({ state: Notification.permission }) :
                originalQuery(parameters)
            );
            // 伪造 plugins
            Object.defineProperty(navigator, 'plugins', {
                get: () => [1, 2, 3, 4, 5],
            });
            // 伪造 languages
            Object.defineProperty(navigator, 'languages', {
                get: () => ['zh-CN', 'zh', 'en'],
            });
        """)

        logger.info("patchright 浏览器启动完成")

    async def new_page(self) -> Page:
        """创建新页面（自动附加网络抓包器）"""
        if not self._context:
            raise RuntimeError("浏览器未启动，请先调用 launch()")
        page = await self._context.new_page()

        # 自动附加网络抓包器
        if self.network_tracer:
            asyncio.create_task(self.network_tracer.attach(page))

        return page

    async def close(self):
        """关闭浏览器"""
        if self._browser:
            await self._browser.close()
        if self._playwright:
            await self._playwright.stop()
        logger.info("浏览器已关闭")

    @property
    def context(self) -> BrowserContext:
        """获取 BrowserContext（用于 Cookie 管理）"""
        if not self._context:
            raise RuntimeError("浏览器未启动，请先调用 launch()")
        return self._context

    @property
    def user_agent(self) -> str:
        """获取当前 User-Agent（API 请求复用）"""
        return (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/124.0.0.0 Safari/537.36"
        )
