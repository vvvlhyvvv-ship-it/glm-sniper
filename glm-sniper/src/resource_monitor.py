"""
资源监控 — 关键时刻记录 CPU/内存，事后复盘
"""
import time
import asyncio
import csv
from pathlib import Path
from dataclasses import dataclass, asdict
from typing import Optional

from loguru import logger


@dataclass
class ResourceSnapshot:
    timestamp_ms: int
    cpu_percent: float
    memory_percent: float


class ResourceMonitor:
    """关键时刻记录本地资源使用情况"""

    def __init__(self, enabled: bool = True, sample_interval: float = 0.5,
                 snapshot_file: str = "logs/resource.csv"):
        self.enabled = enabled
        self.sample_interval = sample_interval
        self.snapshot_file = Path(snapshot_file)
        self._snapshots: list[ResourceSnapshot] = []
        self._running = False
        self._task: Optional[asyncio.Task] = None

    async def start(self):
        """开始采样"""
        if not self.enabled:
            return

        self._running = True
        self._snapshots.clear()

        # 确保目录存在
        self.snapshot_file.parent.mkdir(parents=True, exist_ok=True)

        self._task = asyncio.create_task(self._sample_loop())
        logger.info(f"资源监控已启动 (interval={self.sample_interval}s)")

    async def stop(self) -> list[ResourceSnapshot]:
        """停止采样，保存并返回结果"""
        self._running = False
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

        # 保存到 CSV
        await self._save()
        logger.info(f"资源监控已停止，共 {len(self._snapshots)} 条记录")
        return self._snapshots

    async def _sample_loop(self):
        """采样循环"""
        import psutil

        while self._running:
            try:
                cpu = psutil.cpu_percent(interval=None)
                mem = psutil.virtual_memory().percent
                ts = int(time.time() * 1000)

                self._snapshots.append(ResourceSnapshot(
                    timestamp_ms=ts,
                    cpu_percent=cpu,
                    memory_percent=mem,
                ))
            except Exception as e:
                logger.warning(f"资源采样失败: {e}")

            await asyncio.sleep(self.sample_interval)

    async def _save(self):
        """保存采样数据到 CSV"""
        if not self._snapshots:
            return

        try:
            with open(self.snapshot_file, "w", newline="", encoding="utf-8") as f:
                writer = csv.DictWriter(f, fieldnames=["timestamp_ms", "cpu_percent", "memory_percent"])
                writer.writeheader()
                for snap in self._snapshots:
                    writer.writerow(asdict(snap))
        except Exception as e:
            logger.warning(f"资源监控保存失败: {e}")

    def summary(self) -> dict:
        """返回采样摘要"""
        if not self._snapshots:
            return {"samples": 0}

        cpus = [s.cpu_percent for s in self._snapshots]
        mems = [s.memory_percent for s in self._snapshots]

        return {
            "samples": len(self._snapshots),
            "cpu_avg": sum(cpus) / len(cpus),
            "cpu_max": max(cpus),
            "cpu_min": min(cpus),
            "mem_avg": sum(mems) / len(mems),
            "mem_max": max(mems),
            "mem_min": min(mems),
        }
