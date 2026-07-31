"""
桌面通知 — winotify Windows Toast + 声音
"""
import os
import sys
from pathlib import Path
from typing import Optional

from loguru import logger


class Notifier:
    """桌面通知管理器"""

    def __init__(self, desktop: bool = True, sound: bool = True,
                 sound_file: str = "assets/alert.wav"):
        self.desktop_enabled = desktop
        self.sound_enabled = sound
        self.sound_file = Path(sound_file)

    def notify_success(self, message: str = "抢购成功！请尽快完成支付"):
        """抢购成功通知"""
        logger.success(message)
        self._desktop_toast("✅ 抢购成功", message)
        self._play_sound()

    def notify_failure(self, reason: str = ""):
        """抢购失败通知"""
        msg = f"抢购失败" + (f": {reason}" if reason else "")
        logger.warning(msg)
        self._desktop_toast("❌ 抢购失败", msg)

    def notify_info(self, message: str):
        """一般信息通知"""
        logger.info(message)
        self._desktop_toast("ℹ️ 提示", message)

    def notify_alert(self, title: str, message: str):
        """告警通知（带声音）"""
        logger.warning(f"[{title}] {message}")
        self._desktop_toast(title, message)
        self._play_sound()

    def _desktop_toast(self, title: str, message: str):
        """Windows 桌面通知"""
        if not self.desktop_enabled:
            return

        try:
            from winotify import Notification, audio

            toast = Notification(
                app_id="GLM Sniper",
                title=title,
                msg=message[:256],  # 限制长度
                duration="short",
            )
            toast.set_audio(audio.Default, loop=False)
            toast.show()
        except ImportError:
            logger.debug("winotify 未安装，跳过桌面通知")
        except Exception as e:
            logger.debug(f"桌面通知失败: {e}")

    def _play_sound(self):
        """播放提示音"""
        if not self.sound_enabled:
            return

        try:
            if self.sound_file.exists():
                # Windows 原生播放
                import winsound
                winsound.PlaySound(str(self.sound_file), winsound.SND_FILENAME | winsound.SND_ASYNC)
            else:
                # 系统默认提示音
                import winsound
                winsound.MessageBeep(winsound.MB_ICONEXCLAMATION)
        except ImportError:
            logger.debug("winsound 不可用")
        except Exception as e:
            logger.debug(f"声音播放失败: {e}")
