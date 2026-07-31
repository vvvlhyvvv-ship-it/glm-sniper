"""
网络抓包器 — 自动记录 patchright 浏览器的所有 HTTP 请求/响应

输出到 logs/network_trace.json
"""
import json
import time
from pathlib import Path
from dataclasses import dataclass, field, asdict
from typing import Optional
from loguru import logger


@dataclass
class NetworkEntry:
    id: int
    url: str
    method: str
    status: int = 0
    request_headers: dict = field(default_factory=dict)
    request_body: Optional[str] = None
    response_headers: dict = field(default_factory=dict)
    response_body: Optional[str] = None
    response_body_truncated: bool = False
    start_time: float = 0.0
    end_time: float = 0.0
    duration_ms: int = 0
    resource_type: str = ""


class NetworkTracer:
    MAX_BODY_LENGTH = 50000
    INTERESTING_TYPES = {"xhr", "fetch", "document", "prefetch"}
    API_KEYWORDS = [
        "api", "order", "plan", "stock", "pay", "subscribe",
        "user", "auth", "token", "session", "glm", "coding",
        "precreate", "submit", "biz", "product", "customer",
        "magnitude", "resPack", "pricing", "operation",
    ]

    def __init__(self, output_path: str = "logs/network_trace.json"):
        self.output_path = Path(output_path)
        self.entries: list[NetworkEntry] = []
        self._counter = 0
        self._pending: dict[int, NetworkEntry] = {}  # id(request) → entry
        self._attached = False

    async def attach(self, page):
        """附加到页面 — 直接传协程方法，patchright 会自动调度"""
        if self._attached:
            return

        # 传方法引用，不包 lambda（包了协程不会执行）
        page.on("request", self._on_request_sync)
        page.on("response", self._on_response)

        self._attached = True
        logger.info("网络抓包器已附加到页面")

    # -------- request 处理（同步回调）--------

    def _on_request_sync(self, request):
        """request 事件（同步），过滤不相关后创建 entry"""
        if not self._attached:
            return

        # D-2: 过滤静态资源，只记录业务请求
        if not self._is_relevant(request.url, request.resource_type):
            return

        self._counter += 1
        entry = NetworkEntry(
            id=self._counter,
            url=request.url,
            method=request.method,
            request_headers=dict(request.headers) if request.headers else {},
            start_time=time.time(),
            resource_type=request.resource_type,
        )

        try:
            if request.post_data:
                entry.request_body = request.post_data[:self.MAX_BODY_LENGTH]
        except Exception:
            pass

        # D-3: 用 request._guid（稳定 ID），fallback 到 id()
        key = getattr(request, '_guid', None) or id(request)
        self._pending[key] = entry

    # -------- response 处理（异步回调，patchright 自动调度）--------

    async def _on_response(self, response):
        """response 事件，补全 entry 并 append"""
        if not self._attached:
            return

        # D-3: 通过 response.request._guid 查找 pending entry
        req_id = getattr(response.request, '_guid', None) or id(response.request)
        entry = self._pending.pop(req_id, None)

        if entry is None:
            # 没有对应的 pending request（可能是 request 事件未触发或已被 pop）
            if not self._is_relevant(response.url, response.request.resource_type):
                return
            self._counter += 1
            entry = NetworkEntry(
                id=self._counter,
                url=response.url,
                method=response.request.method,
                request_headers=dict(response.request.headers) if response.request.headers else {},
                start_time=time.time(),
                resource_type=response.request.resource_type,
            )
            try:
                if response.request.post_data:
                    entry.request_body = response.request.post_data[:self.MAX_BODY_LENGTH]
            except Exception:
                pass

        # 补全响应信息
        entry.status = response.status
        entry.response_headers = dict(response.headers) if response.headers else {}
        entry.end_time = time.time()
        entry.duration_ms = int((entry.end_time - entry.start_time) * 1000)

        # 记录响应体
        try:
            body = await response.body()
            text = body.decode("utf-8", errors="replace")
            if len(text) > self.MAX_BODY_LENGTH:
                entry.response_body = text[:self.MAX_BODY_LENGTH]
                entry.response_body_truncated = True
            else:
                entry.response_body = text
        except Exception:
            pass

        self.entries.append(entry)

    # -------- 过滤 --------

    def _is_relevant(self, url: str, resource_type: str) -> bool:
        skip_extensions = (".js", ".css", ".png", ".jpg", ".jpeg", ".gif", ".svg",
                          ".ico", ".woff", ".woff2", ".ttf", ".map", ".webp")
        if any(url.lower().endswith(ext) for ext in skip_extensions):
            return False
        skip_domains = ("google-analytics", "gtm", "baidu.com/hm", "clarity.ms")
        if any(d in url.lower() for d in skip_domains):
            return False
        if resource_type in self.INTERESTING_TYPES:
            return True
        if any(kw in url.lower() for kw in self.API_KEYWORDS):
            return True
        if "bigmodel.cn" in url:
            return True
        return False

    # -------- 保存 --------

    async def save(self, path: str = None):
        output = Path(path) if path else self.output_path
        output.parent.mkdir(parents=True, exist_ok=True)
        data = {
            "exported_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "total_entries": len(self.entries),
            "entries": [asdict(e) for e in self.entries],
        }
        with open(output, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        logger.info(f"网络抓包已保存: {output} ({len(self.entries)} 条)")
        return output

    def print_summary(self):
        if not self.entries:
            print("\n  (无 API 请求记录)\n")
            return
        print("\n" + "=" * 70)
        print("  网络请求记录 (最近 20 条)")
        print("=" * 70)
        for entry in self.entries[-20:]:
            method = entry.method.ljust(6)
            status = str(entry.status).ljust(3)
            duration = f"{entry.duration_ms}ms".rjust(6)
            url_short = entry.url[:80]
            print(f"  {method} {status} {duration} | {url_short}")
        print(f"  共 {len(self.entries)} 条 | 完整日志: {self.output_path}")
        print("=" * 70 + "\n")

    def get_api_entries(self) -> list[NetworkEntry]:
        api_kw = ["order", "pay", "stock", "subscribe", "plan", "precreate", "submit"]
        return [e for e in self.entries if any(kw in e.url.lower() for kw in api_kw)]

    def summarize_for_api_spec(self) -> str:
        api_entries = self.get_api_entries()
        if not api_entries:
            return "  ⚠️ 未捕获到 API 请求"
        lines = ["## 捕获到的 API 请求\n"]
        for e in api_entries:
            lines.append(f"### {e.method} {e.url}")
            lines.append(f"- Status: {e.status}")
            lines.append(f"- Duration: {e.duration_ms}ms")
            if e.request_body:
                lines.append(f"- Request Body: `{e.request_body}`")
            if e.response_body:
                preview = e.response_body[:500]
                if e.response_body_truncated:
                    preview += "\n... (truncated)"
                lines.append(f"- Response Body: ```json\n{preview}\n```")
            lines.append("")
        return "\n".join(lines)
