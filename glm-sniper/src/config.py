"""
配置模型 — pydantic + pydantic-settings，支持环境变量覆盖
"""
from pathlib import Path
from typing import Optional, Literal
from pydantic import BaseModel, Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class TargetConfig(BaseModel):
    plan: str = "lite"
    page_url: str = "https://www.bigmodel.cn/glm-coding"
    api_base: str = "https://www.bigmodel.cn"


class ScheduleConfig(BaseModel):
    target_time: str = "10:00"
    early_start_minutes: int = 10
    high_freq_seconds_before: int = 30


class PollingConfig(BaseModel):
    low_freq_interval: int = 5000
    high_freq_interval: int = 120
    max_poll_after_target: int = 30
    jitter_percent: int = 20


class EngineConfig(BaseModel):
    server_idempotency_confirmed: bool = False
    concurrency: int = 1
    stagger_mode: Literal["performance", "resilient"] = "performance"
    probe_strategy: Literal["dedicated", "pre_order"] = "dedicated"
    fail_threshold: int = 5
    circuit_reset_seconds: int = 30
    fallback_after_fail: int = 5


class TlsConfig(BaseModel):
    impersonate: str = "chrome124"
    fallback_impersonate: str = "chrome120"


class TimeSyncConfig(BaseModel):
    ntp_server: str = "ntp.aliyun.com"
    ntp_probe_count: int = 5
    ema_alpha: float = 0.3
    prefer_response_timestamp: bool = True


class ConnectionConfig(BaseModel):
    warmup_connections: int = 5
    warmup_timeout: float = 5.0
    verify_reuse: bool = True


class TimeoutStageConfig(BaseModel):
    connect: float
    read: float


class TimeoutConfig(BaseModel):
    warmup: TimeoutStageConfig = TimeoutStageConfig(connect=3.0, read=5.0)
    low_freq: TimeoutStageConfig = TimeoutStageConfig(connect=1.0, read=2.0)
    high_freq: TimeoutStageConfig = TimeoutStageConfig(connect=0.8, read=1.5)
    submit: TimeoutStageConfig = TimeoutStageConfig(connect=1.0, read=3.0)


class BrowserConfig(BaseModel):
    headless: bool = False
    viewport: list[int] = [1920, 1080]
    locale: str = "zh-CN"
    timezone: str = "Asia/Shanghai"
    fallback_warmup: bool = True


class SessionConfig(BaseModel):
    path: str = "data/session.json"
    validate_before_hours: int = 1
    pre_flight_check: bool = True
    emergency_relogin: bool = True
    refresh_token_support: bool = False


class ProxyConfig(BaseModel):
    enabled: bool = False
    pool_file: str = ""


class NotificationConfig(BaseModel):
    desktop: bool = True
    sound: bool = True
    sound_file: str = "assets/alert.wav"


class LoggingConfig(BaseModel):
    level: str = "INFO"
    file: str = "logs/sniper.log"
    rotation: str = "10 MB"
    retention: int = 5
    ms_timestamp: bool = True
    redact_secrets: bool = True


class ResourceMonitorConfig(BaseModel):
    enabled: bool = True
    sample_interval: float = 0.5
    snapshot_file: str = "logs/resource.csv"


class AppConfig(BaseSettings):
    """应用配置，支持环境变量 GLM_SNIPER_* 覆盖"""

    model_config = SettingsConfigDict(
        env_prefix="GLM_SNIPER_",
        env_nested_delimiter="__",
        yaml_file=None,
        extra="ignore",
    )

    mode: Literal["dry_run", "live"] = "dry_run"
    target: TargetConfig = TargetConfig()
    schedule: ScheduleConfig = ScheduleConfig()
    polling: PollingConfig = PollingConfig()
    engine: EngineConfig = EngineConfig()
    tls: TlsConfig = TlsConfig()
    time_sync: TimeSyncConfig = TimeSyncConfig()
    connection: ConnectionConfig = ConnectionConfig()
    timeout: TimeoutConfig = TimeoutConfig()
    browser: BrowserConfig = BrowserConfig()
    session: SessionConfig = SessionConfig()
    proxy: ProxyConfig = ProxyConfig()
    notification: NotificationConfig = NotificationConfig()
    logging: LoggingConfig = LoggingConfig()
    resource_monitor: ResourceMonitorConfig = ResourceMonitorConfig()

    @classmethod
    def from_yaml(cls, path: str | Path) -> "AppConfig":
        """从 YAML 文件加载配置"""
        import yaml

        with open(path, "r", encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}

        return cls(**data)


# 全局配置实例（由 main.py 初始化）
config: Optional[AppConfig] = None


def init_config(config_path: str = "config.yaml") -> AppConfig:
    """初始化全局配置"""
    global config
    config = AppConfig.from_yaml(config_path)
    return config


def get_config() -> AppConfig:
    """获取全局配置"""
    if config is None:
        raise RuntimeError("Config not initialized. Call init_config() first.")
    return config
