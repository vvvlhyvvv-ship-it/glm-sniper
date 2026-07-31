"""
敏感字段脱敏工具
"""
import re
from typing import Callable


class SecretRedactor:
    """日志敏感字段脱敏

    挂载到 loguru sink，自动替换敏感字段:
    - pay_url: 只保留后 8 位
    - order_id: 只保留首 4 尾 4
    - token / Bearer: 完全遮蔽
    """

    PATTERNS: list[tuple[str, Callable[[re.Match], str]]] = [
        (r"pay_url=([^\s,\}]+)", lambda m: f"pay_url=***{m.group(1)[-8:]}"),
        (r"order_id=([^\s,\}]+)", lambda m: f"order_id={m.group(1)[:4]}***{m.group(1)[-4:]}" if len(m.group(1)) > 8 else "order_id=***"),
        (r'token[=:]\s*"?([^\s",\}]+)"?', lambda m: f'{m.group(0).split("=")[0] if "=" in m.group(0) else "token"}=***'),
        (r"Bearer\s+([^\s,\)]+)", lambda m: "Bearer ***"),
        (r'"pay_url"\s*:\s*"([^"]+)"', lambda m: f'"pay_url":"***{m.group(1)[-8:]}"'),
        (r'"order_id"\s*:\s*"([^"]+)"', lambda m: f'"order_id":"{m.group(1)[:4]}***{m.group(1)[-4:]}"' if len(m.group(1)) > 8 else '"order_id":"***"'),
        (r'"token"\s*:\s*"([^"]+)"', lambda m: '"token":"***"'),
        (r'"access_token"\s*:\s*"([^"]+)"', lambda m: '"access_token":"***"'),
    ]

    @classmethod
    def redact(cls, text: str) -> str:
        """对文本中的敏感字段进行脱敏处理"""
        for pattern, replacement in cls.PATTERNS:
            text = re.sub(pattern, replacement, text)
        return text

    @classmethod
    def redact_dict(cls, data: dict) -> dict:
        """对字典中的敏感字段进行脱敏（浅层）"""
        sensitive_keys = {"pay_url", "order_id", "token", "access_token", "authorization", "cookie"}
        result = {}
        for k, v in data.items():
            if k in sensitive_keys and isinstance(v, str):
                if len(v) > 8:
                    result[k] = f"{v[:4]}***{v[-4:]}"
                else:
                    result[k] = "***"
            else:
                result[k] = v
        return result
