"""
状态机 — 基于 transitions 库的显式状态机

状态迁移:
    BOOT → LOGIN → TIME_SYNC → IDLE_WAIT → PRE_FLIGHT_CHECK
    → HIGH_FREQ_PROBE → FIRING → SUCCESS/FAILED

降级路径:
    PRE_FLIGHT_CHECK 失败 → EMERGENCY_RELOGIN → FALLBACK_UI
    FIRING 连续失败     → FALLBACK_UI
    熔断                 → CIRCUIT_OPEN → 恢复 → IDLE_WAIT
"""
import asyncio
from enum import Enum
from transitions.extensions.asyncio import AsyncMachine

from loguru import logger


class SniperState(Enum):
    BOOT = "BOOT"
    LOGIN = "LOGIN"
    TIME_SYNC = "TIME_SYNC"
    IDLE_WAIT = "IDLE_WAIT"
    PRE_FLIGHT_CHECK = "PRE_FLIGHT_CHECK"
    HIGH_FREQ_PROBE = "HIGH_FREQ_PROBE"
    FIRING = "FIRING"
    SUCCESS = "SUCCESS"
    FAILED = "FAILED"
    FALLBACK_UI = "FALLBACK_UI"
    EMERGENCY_RELOGIN = "EMERGENCY_RELOGIN"
    CIRCUIT_OPEN = "CIRCUIT_OPEN"
    HALT = "HALT"


class SniperStateMachine:
    """抢购状态机

    每个状态挂载 on_enter / on_exit 回调，
    由 main.py 在初始化时注入回调函数。
    """

    states = [
        {"name": SniperState.BOOT},
        {"name": SniperState.LOGIN},
        {"name": SniperState.TIME_SYNC},
        {"name": SniperState.IDLE_WAIT},
        {"name": SniperState.PRE_FLIGHT_CHECK},
        {"name": SniperState.HIGH_FREQ_PROBE},
        {"name": SniperState.FIRING},
        {"name": SniperState.SUCCESS, "final": True},
        {"name": SniperState.FAILED},
        {"name": SniperState.FALLBACK_UI},
        {"name": SniperState.EMERGENCY_RELOGIN},
        {"name": SniperState.CIRCUIT_OPEN},
        {"name": SniperState.HALT},
    ]

    transitions = [
        # 正常流程
        {"trigger": "all_pass",     "source": SniperState.BOOT,              "dest": SniperState.LOGIN},
        {"trigger": "logged_in",    "source": SniperState.LOGIN,             "dest": SniperState.TIME_SYNC},
        {"trigger": "synced",       "source": SniperState.TIME_SYNC,         "dest": SniperState.IDLE_WAIT},
        {"trigger": "near_target",  "source": SniperState.IDLE_WAIT,         "dest": SniperState.PRE_FLIGHT_CHECK},
        {"trigger": "preflight_ok", "source": SniperState.PRE_FLIGHT_CHECK,  "dest": SniperState.HIGH_FREQ_PROBE},
        {"trigger": "hit",          "source": SniperState.HIGH_FREQ_PROBE,   "dest": SniperState.FIRING},
        {"trigger": "order_ok",     "source": SniperState.FIRING,            "dest": SniperState.SUCCESS},

        # 降级路径
        {"trigger": "order_fail",        "source": SniperState.FIRING,              "dest": SniperState.FAILED},
        {"trigger": "preflight_fail",    "source": SniperState.PRE_FLIGHT_CHECK,    "dest": SniperState.EMERGENCY_RELOGIN},
        {"trigger": "relogin_ok",        "source": SniperState.EMERGENCY_RELOGIN,   "dest": SniperState.HIGH_FREQ_PROBE},
        {"trigger": "relogin_fail",      "source": SniperState.EMERGENCY_RELOGIN,   "dest": SniperState.FALLBACK_UI},
        {"trigger": "api_dead",          "source": SniperState.FIRING,              "dest": SniperState.FALLBACK_UI},
        {"trigger": "fallback_ok",       "source": SniperState.FALLBACK_UI,         "dest": SniperState.SUCCESS},
        {"trigger": "fallback_fail",     "source": SniperState.FALLBACK_UI,         "dest": SniperState.FAILED},

        # 熔断
        {"trigger": "circuit_open", "source": "*", "dest": SniperState.CIRCUIT_OPEN},
        {"trigger": "circuit_retry","source": SniperState.CIRCUIT_OPEN, "dest": SniperState.IDLE_WAIT},

        # 终止
        {"trigger": "give_up", "source": "*", "dest": SniperState.HALT},
    ]

    def __init__(self):
        self.machine = AsyncMachine(
            model=self,
            states=self.states,
            transitions=self.transitions,
            initial=SniperState.BOOT,
            send_event=True,
        )
        self._callbacks: dict[SniperState, dict] = {}

    def on_enter(self, state: SniperState, callback):
        """注册状态进入回调"""
        if state not in self._callbacks:
            self._callbacks[state] = {}
        self._callbacks[state]["on_enter"] = callback

    def on_exit(self, state: SniperState, callback):
        """注册状态退出回调"""
        if state not in self._callbacks:
            self._callbacks[state] = {}
        self._callbacks[state]["on_exit"] = callback

    # ================================================================
    # 自动触发的回调（transitions 库调用 after_state 时执行）
    # ================================================================

    async def after_BOOT(self, event=None):
        await self._invoke(SniperState.BOOT, "on_enter", event)

    async def after_LOGIN(self, event=None):
        await self._invoke(SniperState.LOGIN, "on_enter", event)

    async def after_TIME_SYNC(self, event=None):
        await self._invoke(SniperState.TIME_SYNC, "on_enter", event)

    async def after_IDLE_WAIT(self, event=None):
        await self._invoke(SniperState.IDLE_WAIT, "on_enter", event)

    async def after_PRE_FLIGHT_CHECK(self, event=None):
        await self._invoke(SniperState.PRE_FLIGHT_CHECK, "on_enter", event)

    async def after_HIGH_FREQ_PROBE(self, event=None):
        await self._invoke(SniperState.HIGH_FREQ_PROBE, "on_enter", event)

    async def after_FIRING(self, event=None):
        await self._invoke(SniperState.FIRING, "on_enter", event)

    async def after_SUCCESS(self, event=None):
        await self._invoke(SniperState.SUCCESS, "on_enter", event)

    async def after_FAILED(self, event=None):
        await self._invoke(SniperState.FAILED, "on_enter", event)

    async def after_FALLBACK_UI(self, event=None):
        await self._invoke(SniperState.FALLBACK_UI, "on_enter", event)

    async def after_EMERGENCY_RELOGIN(self, event=None):
        await self._invoke(SniperState.EMERGENCY_RELOGIN, "on_enter", event)

    async def after_CIRCUIT_OPEN(self, event=None):
        await self._invoke(SniperState.CIRCUIT_OPEN, "on_enter", event)

    async def after_HALT(self, event=None):
        await self._invoke(SniperState.HALT, "on_enter", event)

    async def _invoke(self, state: SniperState, hook: str, event=None):
        """调用注册的回调"""
        callbacks = self._callbacks.get(state, {})
        cb = callbacks.get(hook)
        if cb:
            if event is not None:
                await cb(event)
            else:
                await cb()
