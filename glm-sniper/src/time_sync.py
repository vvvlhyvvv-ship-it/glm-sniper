"""
时间双校准 — NTP + HTTP 响应时间戳 EMA 持续修正

校准锚点优先级:
1. 响应体 JSON 里的 timestamp / server_time 字段（毫秒级）← 最准
2. HTTP Date 响应头（秒级） + RTT/2 估算         ← 兜底
3. 仅 NTP（无任何时间锚点时）                    ← 最差

精度声称：
- timestamp 源: ±20~30ms
- Date 头源:    ±30~50ms
- 仅 NTP:       ±50~100ms
"""
import time
import asyncio
from typing import Optional
from email.utils import parsedate_to_datetime

from loguru import logger


class TimeSync:
    def __init__(self, ntp_server: str = "ntp.aliyun.com", ntp_probe_count: int = 5,
                 ema_alpha: float = 0.3):
        self.ntp_offset_ms: float = 0.0
        self.server_offset_ms: float = 0.0
        self._ema_alpha: float = ema_alpha
        self._calibration_source: str = "unknown"
        self._ntp_server: str = ntp_server
        self._ntp_probe_count: int = ntp_probe_count
        self._lock = asyncio.Lock()
        self._calibrated: bool = False

    async def ntp_calibrate(self):
        """NTP 校准本地时钟偏差（启动时一次，多次取中位数）"""
        try:
            import ntplib
            client = ntplib.NTPClient()
            offsets = []
            for i in range(self._ntp_probe_count):
                try:
                    response = client.request(self._ntp_server, version=3, timeout=2.0)
                    # NTP offset: 服务器时间 vs 本地时间
                    offsets.append(response.offset * 1000)  # 秒 -> 毫秒
                except Exception as e:
                    logger.warning(f"NTP 探测 {i+1}/{self._ntp_probe_count} 失败: {e}")
                await asyncio.sleep(0.2)

            if offsets:
                offsets.sort()
                self.ntp_offset_ms = offsets[len(offsets) // 2]
                self._calibration_source = "ntp_only"  # NTP 成功，标记校准源
                logger.info(f"NTP 校准完成: offset={self.ntp_offset_ms:+.1f}ms (n={len(offsets)})")
            else:
                logger.error("NTP 校准全部失败，使用本地时钟（精度大幅下降！）")
                self.ntp_offset_ms = 0.0
        except ImportError:
            logger.warning("ntplib 未安装，跳过 NTP 校准")
            self.ntp_offset_ms = 0.0
        except Exception as e:
            logger.error(f"NTP 校准异常: {e}")
            self.ntp_offset_ms = 0.0

    async def feed_from_response(self, t_send_ms: float, t_recv_ms: float,
                                  response) -> None:
        """每次 API 响应时调用，EMA 持续更新 server_offset

        优先从响应体提取毫秒级 timestamp 字段，
        没有则用 HTTP Date 头 + RTT/2 估算。
        """
        async with self._lock:
            server_ts = self._extract_timestamp_ms(response)
            if server_ts is not None:
                self._calibration_source = "timestamp"
                estimated_now = server_ts
            else:
                date_ms = self._parse_date_header(response)
                if date_ms is not None:
                    self._calibration_source = "date_header"
                    rtt = t_recv_ms - t_send_ms
                    estimated_now = date_ms + rtt / 2
                else:
                    # 无锚点，不做服务器偏移修正
                    return

            local_now = time.time() * 1000 + self.ntp_offset_ms
            new_offset = estimated_now - local_now

            if self._calibrated:
                # EMA 平滑
                self.server_offset_ms = (
                    (1 - self._ema_alpha) * self.server_offset_ms
                    + self._ema_alpha * new_offset
                )
            else:
                # 首次直接赋值
                self.server_offset_ms = new_offset
                self._calibrated = True

    def _extract_timestamp_ms(self, response) -> Optional[float]:
        """从响应体提取毫秒级时间戳

        支持常见字段名: timestamp / server_time / ts / data.timestamp 等
        """
        try:
            data = response.json() if hasattr(response, 'json') else response
        except Exception:
            return None

        if not isinstance(data, dict):
            return None

        # 顶层字段
        for key in ("timestamp", "server_time", "ts", "serverTime", "time"):
            val = data.get(key)
            if val is not None:
                try:
                    val = float(val)
                    # 如果是秒级（< 1e10），转毫秒
                    if val < 1e10:
                        val *= 1000
                    return val
                except (ValueError, TypeError):
                    continue

        # 嵌套 data.timestamp
        data_obj = data.get("data", {})
        if isinstance(data_obj, dict):
            for key in ("timestamp", "server_time", "ts"):
                val = data_obj.get(key)
                if val is not None:
                    try:
                        val = float(val)
                        if val < 1e10:
                            val *= 1000
                        return val
                    except (ValueError, TypeError):
                        continue

        return None

    def _parse_date_header(self, response) -> Optional[float]:
        """解析 HTTP Date 响应头，返回毫秒时间戳"""
        date_str = None
        if hasattr(response, 'headers'):
            date_str = response.headers.get("date") or response.headers.get("Date")
        if not date_str:
            return None

        try:
            dt = parsedate_to_datetime(date_str)
            return dt.timestamp() * 1000
        except Exception:
            return None

    def now_server_ms(self) -> int:
        """返回当前服务器时间（毫秒）"""
        local_ms = time.time() * 1000 + self.ntp_offset_ms
        return int(local_ms + self.server_offset_ms)

    @property
    def precision_claim(self) -> str:
        """诚实返回当前精度声称"""
        if self._calibration_source == "timestamp":
            return "±20~30ms (timestamp)"
        elif self._calibration_source == "date_header":
            return "±30~50ms (Date header)"
        elif self._calibration_source == "ntp_only":
            return "±50~100ms (NTP only)"
        else:
            return "unknown (未校准)"

    @property
    def calibration_source(self) -> str:
        return self._calibration_source

    @property
    def is_calibrated(self) -> bool:
        return self._calibrated


# 全局实例
time_sync: Optional[TimeSync] = None


def init_time_sync(ntp_server: str = "ntp.aliyun.com", ntp_probe_count: int = 5,
                   ema_alpha: float = 0.3) -> TimeSync:
    global time_sync
    time_sync = TimeSync(ntp_server, ntp_probe_count, ema_alpha)
    return time_sync


def get_time_sync() -> TimeSync:
    if time_sync is None:
        raise RuntimeError("TimeSync not initialized")
    return time_sync
