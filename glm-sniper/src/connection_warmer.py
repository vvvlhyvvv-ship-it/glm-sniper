"""
连接池预热 — 提前建立 TCP+TLS 长连接 + 复用验证

⚠️ curl_cffi 的连接复用需抓包实测确认
   验证方法: 发 HEAD 后立即发 POST，抓包看是否复用同一 TCP 连接
"""
import asyncio
from pathlib import Path
from typing import TYPE_CHECKING

from loguru import logger

if TYPE_CHECKING:
    from src.api.client import ApiClient


class ConnectionWarmer:
    """提前建立 TCP+TLS 长连接，关键时刻零握手延迟"""

    def __init__(self, warmup_connections: int = 5, warmup_timeout: float = 5.0,
                 verify_reuse: bool = True):
        self.warmup_connections = warmup_connections
        self.warmup_timeout = warmup_timeout
        self.verify_reuse = verify_reuse
        self._warmed = False

    async def warmup(self, client: "ApiClient", base_url: str) -> bool:
        """向目标域名发起多个请求建立连接池"""
        urls = [
            f"{base_url}/api/user/info",
            f"{base_url}/glm-coding",
            f"{base_url}/",
        ]

        tasks = []
        for url in urls * (self.warmup_connections // len(urls) + 1):
            tasks.append(self._warmup_one(client, url))

        results = await asyncio.gather(*tasks[:self.warmup_connections], return_exceptions=True)
        success = sum(1 for r in results if not isinstance(r, Exception))

        self._warmed = success > 0
        logger.info(f"连接预热完成: {success}/{self.warmup_connections}")
        return self._warmed

    async def _warmup_one(self, client: "ApiClient", url: str) -> None:
        """发起单次预热请求"""
        try:
            resp = await client.head(url, timeout=(3.0, self.warmup_timeout))
            return resp
        except Exception:
            # 预热失败容忍，HEAD 可能不被支持
            pass

    async def warmup_browser(self, page, target_url: str):
        """预热兜底浏览器页面（后台加载）"""
        await page.goto(target_url, wait_until="domcontentloaded")
        logger.info("兜底浏览器页面预加载完成")

    async def verify(self):
        """验证连接复用（需手动抓包确认）

        输出提示：如何在 mitmproxy/Wireshark 中观察连接复用
        """
        if not self.verify_reuse:
            return

        logger.info(
            "⚠️ 连接复用验证需手动抓包: "
            "mitmproxy 或 Chrome DevTools Network 面板，"
            "观察连续请求是否复用同一 TCP 连接（相同源端口 + TLS Session ID）"
        )

    @property
    def is_warmed(self) -> bool:
        return self._warmed
