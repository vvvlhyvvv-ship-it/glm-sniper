"""
HTTP 客户端 — 支持 httpx（默认）/ curl_cffi（TLS 指纹伪装，可选）

核心特性:
- 自动选择后端: curl_cffi > httpx
- 按阶段分级超时（warmup / low_freq / high_freq / submit）
- 内置熔断器
- 请求头严格对齐前端浏览器

注意: curl_cffi 在 Windows 上可能不可用（需 C 编译工具链），
      此时自动降级为 httpx，TLS 指纹伪装能力丧失但不影响核心功能。
"""
import time
import asyncio
from enum import Enum
from typing import Optional, Any
from dataclasses import dataclass

from loguru import logger

# ================================================================
# 后端选择
# ================================================================

_CURL_CFFI_AVAILABLE = False
try:
    from curl_cffi.requests import AsyncSession as CurlAsyncSession
    _CURL_CFFI_AVAILABLE = True
    logger.info("curl_cffi 可用，TLS 指纹伪装已启用")
except ImportError:
    logger.warning("curl_cffi 不可用（Windows 需编译安装），降级为 httpx，TLS 指纹伪装不可用")

import httpx


class TimeoutStage(Enum):
    WARMUP = "warmup"
    LOW_FREQ = "low_freq"
    HIGH_FREQ = "high_freq"
    SUBMIT = "submit"


@dataclass
class CircuitBreaker:
    fail_threshold: int = 5
    reset_timeout: float = 30.0
    _fail_count: int = 0
    _open_since: float = 0.0
    _is_open: bool = False

    def record_success(self):
        self._fail_count = 0
        if self._is_open:
            logger.info("熔断器闭合（恢复）")
            self._is_open = False

    def record_failure(self):
        self._fail_count += 1
        if self._fail_count >= self.fail_threshold and not self._is_open:
            self._is_open = True
            self._open_since = time.time()
            logger.warning(f"熔断器开路！连续失败 {self._fail_count} 次，{self.reset_timeout}s 后尝试恢复")

    def is_open(self) -> bool:
        if not self._is_open:
            return False
        if time.time() - self._open_since > self.reset_timeout:
            logger.info("熔断器半开（尝试恢复）")
            self._is_open = False
            self._fail_count = 0
            return False
        return True

    def reset(self):
        self._fail_count = 0
        self._is_open = False


class CircuitOpenError(Exception):
    pass


class ApiClient:
    """HTTP API 客户端（httpx / curl_cffi 双后端）"""

    def __init__(self, base_url: str, session_headers: dict,
                 impersonate: str = "chrome124",
                 timeout_config: Optional[dict] = None,
                 fail_threshold: int = 5,
                 circuit_reset_seconds: float = 30.0,
                 use_curl_cffi: Optional[bool] = None):
        self.base_url = base_url.rstrip("/")

        # 决定后端
        if use_curl_cffi is None:
            use_curl_cffi = _CURL_CFFI_AVAILABLE

        self._use_curl_cffi = use_curl_cffi
        self._session_headers = session_headers

        if use_curl_cffi and _CURL_CFFI_AVAILABLE:
            # 注意: curl_cffi 各版本参数不同，http2 等参数可能不被旧版支持
            try:
                self._session = CurlAsyncSession(
                    impersonate=impersonate,
                    timeout=30,
                    headers=session_headers,
                )
            except TypeError:
                # 旧版 curl_cffi 不支持某些参数，降级为 httpx
                logger.warning("curl_cffi 参数不兼容，降级为 httpx")
                self._session = httpx.AsyncClient(
                    http2=True,
                    timeout=30.0,
                    headers=session_headers,
                    follow_redirects=True,
                )
                self._backend = "httpx"
                self._use_curl_cffi = False
            else:
                self._backend = "curl_cffi"
        else:
            self._session = httpx.AsyncClient(
                http2=True,
                timeout=30.0,
                headers=session_headers,
                follow_redirects=True,
            )
            self._backend = "httpx"

        logger.info(f"ApiClient 后端: {self._backend} (TLS伪装={'✅' if use_curl_cffi else '❌'})")

        # 超时配置
        self._timeouts: dict[TimeoutStage, tuple[float, float]] = {}
        if timeout_config:
            for stage_name, stage_cfg in timeout_config.items():
                try:
                    stage = TimeoutStage(stage_name)
                    # timeout_config 可能是 dict 或 pydantic model
                    if isinstance(stage_cfg, dict):
                        self._timeouts[stage] = (stage_cfg["connect"], stage_cfg["read"])
                    else:
                        self._timeouts[stage] = (stage_cfg.connect, stage_cfg.read)
                except (ValueError, KeyError):
                    pass

        if TimeoutStage.HIGH_FREQ not in self._timeouts:
            self._timeouts[TimeoutStage.HIGH_FREQ] = (0.8, 1.5)
        if TimeoutStage.SUBMIT not in self._timeouts:
            self._timeouts[TimeoutStage.SUBMIT] = (1.0, 3.0)

        # 熔断器
        self._circuit = CircuitBreaker(
            fail_threshold=fail_threshold,
            reset_timeout=circuit_reset_seconds,
        )

    @property
    def circuit(self) -> CircuitBreaker:
        return self._circuit

    @property
    def backend(self) -> str:
        return self._backend

    def _get_timeout(self, stage: TimeoutStage) -> Any:
        t = self._timeouts.get(stage, (1.0, 3.0))
        if self._use_curl_cffi:
            return t  # curl_cffi: tuple (connect, read)
        else:
            return httpx.Timeout(connect=t[0], read=t[1], write=t[1], pool=t[0])

    async def request(self, method: str, path: str,
                      json: Optional[dict] = None,
                      data: Optional[Any] = None,
                      headers: Optional[dict] = None,
                      stage: TimeoutStage = TimeoutStage.HIGH_FREQ,
                      retry: int = 0,
                      **kwargs) -> Any:
        """发送 HTTP 请求（带熔断 + 重试）"""
        if self._circuit.is_open():
            raise CircuitOpenError("熔断器开路，拒绝请求")

        url = f"{self.base_url}{path}" if not path.startswith("http") else path
        # kwargs 中的 timeout 覆盖 stage 默认超时
        timeout = kwargs.pop("timeout", None) or self._get_timeout(stage)

        last_error = None
        for attempt in range(retry + 1):
            try:
                resp = await self._session.request(
                    method=method,
                    url=url,
                    json=json,
                    data=data,
                    headers=headers,
                    timeout=timeout,
                    **kwargs,
                )
                # 记录 api_client 直连请求（不经过浏览器，network_tracer 抓不到）
                logger.debug(f"API直连 {method} {path} -> {resp.status_code} ({resp.headers.get('content-length','?')}B)")
                if resp.status_code < 500:
                    self._circuit.record_success()
                    return resp
                else:
                    last_error = Exception(f"HTTP {resp.status_code}: {resp.text[:200]}")
                    logger.warning(f"{method} {path} -> {resp.status_code} (attempt {attempt+1})")
            except CircuitOpenError:
                raise
            except Exception as e:
                last_error = e
                logger.warning(f"{method} {path} 请求异常 (attempt {attempt+1}): {e}")

            if attempt < retry:
                wait = 2 ** attempt * 0.1
                await asyncio.sleep(wait)

        self._circuit.record_failure()
        if last_error:
            raise last_error
        raise Exception(f"{method} {path} 请求失败")

    async def get(self, path: str, **kwargs) -> Any:
        return await self.request("GET", path, **kwargs)

    async def post(self, path: str, **kwargs) -> Any:
        return await self.request("POST", path, **kwargs)

    async def head(self, path: str, **kwargs) -> Any:
        return await self.request("HEAD", path, **kwargs)

    async def close(self):
        try:
            await self._session.aclose()
        except Exception:
            pass

    @classmethod
    def build_headers(cls, user_agent: str, token: str = "",
                       cookie: str = "", referer: str = "",
                       origin: str = "") -> dict:
        headers = {
            "User-Agent": user_agent,
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            "Accept-Encoding": "gzip, deflate, br",
            "Content-Type": "application/json",
            "Sec-Fetch-Dest": "empty",
            "Sec-Fetch-Mode": "cors",
            "Sec-Fetch-Site": "same-origin",
        }
        if token:
            headers["Authorization"] = f"Bearer {token}"
        if cookie:
            headers["Cookie"] = cookie
        if referer:
            headers["Referer"] = referer
        if origin:
            headers["Origin"] = origin
        return headers
