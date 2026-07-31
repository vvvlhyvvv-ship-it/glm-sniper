"""
毫秒戳日志 — loguru 封装 + 脱敏过滤器
"""
import sys
from pathlib import Path
from loguru import logger

from src.secret import SecretRedactor


def setup_logging(
    level: str = "INFO",
    log_file: str = "logs/sniper.log",
    rotation: str = "10 MB",
    retention: int = 5,
    ms_timestamp: bool = True,
    redact_secrets: bool = True,
):
    """初始化 loguru 日志系统"""

    # 移除默认 handler
    logger.remove()

    # 时间格式
    if ms_timestamp:
        time_fmt = "{time:YYYY-MM-DD HH:mm:ss.SSSSSS}"
    else:
        time_fmt = "{time:YYYY-MM-DD HH:mm:ss}"

    log_format = (
        f"<green>{time_fmt}</green> | "
        "<level>{level: <8}</level> | "
        "<cyan>{extra[state]: <16}</cyan> | "
        "<level>{message}</level>"
    )

    # 控制台输出（不脱敏，方便开发调试）
    logger.add(
        sys.stderr,
        format=log_format,
        level=level,
        colorize=True,
        backtrace=True,
        diagnose=True,
    )

    # 文件输出
    file_format = f"{time_fmt} | {{level: <8}} | [{{extra[state]: <16}}] | {{message}}"

    if redact_secrets:
        # 文件写入前脱敏
        def redact_filter(record):
            record["message"] = SecretRedactor.redact(record["message"])
            return True

        logger.add(
            log_file,
            format=file_format,
            level=level,
            rotation=rotation,
            retention=retention,
            encoding="utf-8",
            filter=redact_filter,
        )
    else:
        logger.add(
            log_file,
            format=file_format,
            level=level,
            rotation=rotation,
            retention=retention,
            encoding="utf-8",
        )

    # 绑定默认 state（在状态机 on_enter 中动态更新）
    logger.configure(extra={"state": "BOOT"})

    # ✅ 替代 print
    logger.info("Logger 初始化完成")

    return logger


def update_state(state_name: str):
    """更新当前状态名，后续日志自动带状态前缀"""
    logger.configure(extra={"state": state_name})


__all__ = ["logger", "setup_logging", "update_state"]
