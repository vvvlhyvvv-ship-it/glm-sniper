"""
登录态管理 — 微信扫码 + Session 持久化 + 紧急重登

Session 数据结构:
{
    "cookie_header": "key1=val1; key2=val2",  # Cookie 字符串（API 请求用）
    "token": "xxx",                            # Bearer token
    "user_agent": "Chrome/124...",             # API 请求 UA 需与浏览器一致
    "expire_at": "2026-07-17T10:00:00",        # 预估过期时间
    "created_at": "2026-07-16T09:50:00",
}
"""
import json
import time
import asyncio
from pathlib import Path
from datetime import datetime, timedelta
from dataclasses import dataclass, asdict
from typing import Optional, TYPE_CHECKING

from loguru import logger

from src.api.client import ApiClient

if TYPE_CHECKING:
    from src.login.browser import BrowserManager


@dataclass
class SessionData:
    cookie_header: str
    token: str = ""
    user_agent: str = ""
    expire_at: str = ""
    created_at: str = ""

    def is_expired(self) -> bool:
        """判断是否已过期"""
        if not self.expire_at:
            return False
        try:
            expire = datetime.fromisoformat(self.expire_at)
            return datetime.now() > expire
        except (ValueError, TypeError):
            return False

    def is_near_expiry(self, hours: int = 1) -> bool:
        """判断是否即将过期（N小时内）"""
        if not self.expire_at:
            return False
        try:
            expire = datetime.fromisoformat(self.expire_at)
            return datetime.now() + timedelta(hours=hours) > expire
        except (ValueError, TypeError):
            return False

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "SessionData":
        return cls(**{k: v for k, v in data.items() if k in cls.__dataclass_fields__})


class LoginManager:
    """登录态管理器

    流程:
    1. restore_or_login(): 优先从文件恢复 Session
    2. 无效/不存在 → 打开浏览器微信扫码
    3. 扫码成功 → 抓取 Cookie + Token → 持久化
    4. 验证 + 紧急重登

    职责边界: 仅负责"拿到可用的 Cookie + Token"，不参与抢购
    """

    # 智谱登录页
    LOGIN_URL = "https://www.bigmodel.cn/login"
    # 登录成功后的跳转页面（用于检测登录完成）
    SUCCESS_INDICATOR_URL = "bigmodel.cn"  # URL 中包含此字符串且不含 "login"

    def __init__(self, browser_manager: "BrowserManager",
                 session_path: str = "data/session.json",
                 refresh_token_support: bool = False):
        self.bm = browser_manager
        self.session_path = Path(session_path)
        self.refresh_token_support = refresh_token_support
        self._session: Optional[SessionData] = None

    @property
    def session(self) -> Optional[SessionData]:
        return self._session

    @property
    def user_agent(self) -> str:
        return self.bm.user_agent

    # ================================================================
    # 主流程
    # ================================================================

    async def restore_or_login(self) -> SessionData:
        """智能登录：优先从文件恢复，无效则扫码"""
        # 1. 尝试从文件恢复
        saved = self._load_session()
        if saved and not saved.is_expired():
            logger.info("从文件恢复 Session")
            # 快速验证
            valid = await self._validate_quick(saved)
            if valid:
                self._session = saved
                logger.info("Session 验证通过")
                return saved
            else:
                logger.warning("恢复的 Session 已失效")

        # 2. 需要扫码
        logger.info("需要进行微信扫码登录")
        return await self.wechat_scan_login()

    async def wechat_scan_login(self, timeout: int = 180) -> SessionData:
        """微信扫码登录

        打开浏览器展示微信扫码页面，等待用户扫码确认。
        """
        if not self.bm._context:
            await self.bm.launch()

        page = await self.bm.new_page()

        # 导航到登录页
        logger.info(f"打开登录页: {self.LOGIN_URL}")
        await page.goto(self.LOGIN_URL, wait_until="domcontentloaded")

        # 等待用户扫码（检测页面跳转 / Cookie 变化）
        logger.info("请在浏览器中扫码登录...")
        print("\n" + "=" * 50)
        print("  ⚠️  请在打开的浏览器窗口中扫码登录")
        print("  （微信扫码 / 手机号验证码）")
        print("=" * 50 + "\n")

        start = time.time()
        while time.time() - start < timeout:
            await asyncio.sleep(1.5)

            # 检测是否登录成功
            url = page.url
            if self.SUCCESS_INDICATOR_URL in url and "login" not in url.lower():
                logger.info("检测到登录成功（URL 变化）")
                break

            # 检查 Cookie 中是否有登录态
            cookies = await self.bm.context.cookies()
            auth_cookies = [c for c in cookies if c.get("name", "").lower() in
                          ("token", "authorization", "session", "sid", "jwt", "access_token")]
            if auth_cookies:
                logger.info("检测到登录成功（Cookie 出现认证字段）")
                break
        else:
            logger.error("扫码登录超时！")
            raise TimeoutError("微信扫码登录超时，请重试")

        # 额外等待确保登录态稳定
        await asyncio.sleep(2)

        # 抓取 Session 数据
        session = await self._capture_session()
        self._session = session

        # 持久化
        self._save_session(session)
        logger.info("Session 已保存到 {}" , self.session_path)

        await page.close()
        return session

    # ================================================================
    # Session 抓取与持久化
    # ================================================================

    async def _capture_session(self) -> SessionData:
        """从浏览器抓取 Cookie、Token、UA"""
        cookies = await self.bm.context.cookies()

        # 构建 Cookie header 字符串
        cookie_parts = [f"{c['name']}={c['value']}" for c in cookies]
        cookie_header = "; ".join(cookie_parts)

        # 提取 token（优先 bigmodel_token_production cookie）
        token = ""
        for c in cookies:
            name = c.get("name", "")
            if name == "bigmodel_token_production":
                token = c.get("value", "")
                break
        # 回退：搜其他常见 token 名
        if not token:
            for c in cookies:
                if c.get("name", "").lower() in ("token", "authorization", "access_token", "jwt"):
                    token = c.get("value", "")
                    break

        # 如果 Cookie 中没有 token，尝试从页面 localStorage 提取
        if not token:
            try:
                pages = self.bm.context.pages
                if pages:
                    token = await pages[0].evaluate("() => localStorage.getItem('token') || ''")
            except Exception:
                pass

        # 预估过期时间（Cookie 中最小的 max_age / expires）
        expire_at = self._estimate_expiry(cookies)

        session = SessionData(
            cookie_header=cookie_header,
            token=token,
            user_agent=self.bm.user_agent,
            expire_at=expire_at,
            created_at=datetime.now().isoformat(),
        )

        logger.info(f"Session 抓取完成: token={'有' if token else '无'}, "
                    f"cookies={len(cookies)}个, expire={expire_at or '未知'}")

        return session

    def _estimate_expiry(self, cookies: list) -> str:
        """从 Cookie 列表估算过期时间"""
        min_expire = None
        for c in cookies:
            expire_val = c.get("expires")
            if expire_val and expire_val > 0:
                dt = datetime.fromtimestamp(expire_val)
                if min_expire is None or dt < min_expire:
                    min_expire = dt

        if min_expire:
            return min_expire.isoformat()
        # 默认 24 小时
        return (datetime.now() + timedelta(hours=24)).isoformat()

    # ================================================================
    # 验证
    # ================================================================

    async def validate_session(self, client: Optional[ApiClient] = None) -> bool:
        """验证当前 Session 是否有效"""
        if not self._session:
            return False

        if client:
            return await self._validate_with_client(client)

        return await self._validate_quick(self._session)

    async def _validate_quick(self, session: SessionData) -> bool:
        """快速验证（需要浏览器页面）"""
        try:
            pages = self.bm.context.pages if self.bm._context else []
            if not pages:
                return not session.is_expired()
            page = pages[0]
            await page.goto("https://www.bigmodel.cn/glm-coding", wait_until="domcontentloaded")
            url = page.url
            # 如果跳转到登录页，说明 Cookie 失效
            if "login" in url.lower():
                return False
            return True
        except Exception:
            return not session.is_expired()

    async def _validate_with_client(self, client: ApiClient) -> bool:
        """通过 API 客户端验证"""
        try:
            resp = await client.get("/api/user/info", stage="low_freq")
            return resp.status_code == 200
        except Exception:
            return False

    # ================================================================
    # 高频前最后验证 + 紧急重登
    # ================================================================

    async def pre_flight_check(self, client: ApiClient) -> bool:
        """进入高频探测前的最后验证（09:59:30 执行）

        v2.2: 失败 → 紧急重登(1次) → 仍失败 → 触发 UI 兜底（不再直接 HALT）
        """
        ok = await self.validate_session(client)
        if ok:
            logger.info("PRE_FLIGHT_CHECK: Session 验证通过")
            return True

        logger.error("PRE_FLIGHT_CHECK: Session 验证失败！尝试紧急恢复...")

        # 1. 尝试 refresh_token
        refreshed = await self._try_refresh_token()
        if refreshed:
            logger.info("紧急重登成功（refresh_token）")
            return True

        # 2. 尝试浏览器 Cookie 复用
        cookie_ok = await self._try_browser_cookie_fallback()
        if cookie_ok:
            logger.info("紧急恢复成功（浏览器 Cookie 复用）")
            return True

        # 3. 全部失败
        logger.error("紧急恢复全部失败，将触发 UI 兜底")
        return False

    async def _try_refresh_token(self) -> bool:
        """尝试用 refresh_token 续期（需智谱支持）"""
        if not self.refresh_token_support:
            logger.debug("refresh_token 不支持，跳过")
            return False

        # TODO: 抓包确认智谱是否支持 refresh_token
        logger.warning("refresh_token 刷新未实现（需抓包确认接口）")
        return False

    async def _try_browser_cookie_fallback(self) -> bool:
        """从浏览器页面提取最新 Cookie

        API 侧 Cookie 和浏览器 Cookie 同源，
        如果 API 侧失效但浏览器侧仍有效，可提取恢复。
        """
        try:
            if not self.bm._context:
                return False

            pages = self.bm.context.pages
            if not pages:
                return False

            # 检查浏览器页面是否还登录着
            page = pages[0]
            await page.goto("https://www.bigmodel.cn/glm-coding", wait_until="domcontentloaded")
            await asyncio.sleep(1)

            if "login" in page.url.lower():
                logger.warning("浏览器侧 Cookie 也已失效")
                return False

            # 提取最新 Cookie
            session = await self._capture_session()
            self._session = session
            self._save_session(session)
            return True

        except Exception as e:
            logger.warning(f"浏览器 Cookie 恢复失败: {e}")
            return False

    # ================================================================
    # 持久化
    # ================================================================

    def _save_session(self, session: SessionData):
        """保存 Session 到文件"""
        try:
            self.session_path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.session_path, "w", encoding="utf-8") as f:
                json.dump(session.to_dict(), f, ensure_ascii=False, indent=2)
        except Exception as e:
            logger.warning(f"Session 保存失败: {e}")

    def _load_session(self) -> Optional[SessionData]:
        """从文件加载 Session"""
        try:
            if not self.session_path.exists():
                logger.info("Session 文件不存在")
                return None
            with open(self.session_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            session = SessionData.from_dict(data)
            logger.info(f"Session 加载成功: created={session.created_at}, expire={session.expire_at}")
            return session
        except Exception as e:
            logger.warning(f"Session 加载失败: {e}")
            return None
