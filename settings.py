from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
import os
import re


ROOT = Path(__file__).resolve().parent
LOCAL_ZONE = timezone(timedelta(hours=8), "Asia/Shanghai")
EMAIL_PATTERN = re.compile(r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+")


def load_local_env(path: Path = ROOT / ".env") -> None:
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        key, equals, value = line.partition("=")
        key = key.strip()
        if not equals or not re.fullmatch(r"[A-Z_][A-Z0-9_]*", key):
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if key not in os.environ or (key.startswith("DEEPSEEK_") and not os.environ[key].strip()):
            os.environ[key] = value


@dataclass(frozen=True)
class MailSettings:
    host: str
    port: int
    security: str
    sender: str
    username: str
    password: str


@dataclass(frozen=True)
class Settings:
    data_dir: Path
    port: int
    delivery_time: time
    model_configured: bool
    mail: MailSettings | None

    @classmethod
    def from_env(cls) -> "Settings":
        configured_time = os.getenv("BRIEFING_TIME", "08:00")
        if not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", configured_time):
            raise ValueError("BRIEFING_TIME 必须是 HH:MM 格式的北京时间，例如 08:00。")
        port = read_port("BRIEFING_PORT", 8765)
        data_dir = Path(os.getenv("BRIEFING_DATA_DIR") or ROOT / "data")
        if not data_dir.is_absolute():
            data_dir = ROOT / data_dir
        host = os.getenv("SMTP_HOST", "").strip()
        sender = os.getenv("SMTP_FROM", "").strip()
        mail = None
        if host or sender:
            if not host or len(sender) > 254 or not EMAIL_PATTERN.fullmatch(sender):
                raise ValueError("启用邮件推送时，请填写 SMTP_HOST 和有效的 SMTP_FROM 邮箱地址。")
            security = os.getenv("SMTP_SECURITY", "starttls").lower().strip()
            if security not in {"starttls", "ssl"}:
                raise ValueError("SMTP_SECURITY 可设置为 starttls 或 ssl。")
            username = os.getenv("SMTP_USERNAME", "")
            password = os.getenv("SMTP_PASSWORD", "")
            if bool(username) != bool(password):
                raise ValueError("SMTP_USERNAME 和 SMTP_PASSWORD 需要同时填写或同时留空。")
            mail = MailSettings(host, read_port("SMTP_PORT", 465 if security == "ssl" else 587),
                                security, sender, username, password)
        return cls(data_dir.resolve(), port, time.fromisoformat(configured_time),
                   bool(os.getenv("DEEPSEEK_API_KEY", "").strip()), mail)

    def next_delivery(self, now: datetime) -> datetime:
        local_now = now.astimezone(LOCAL_ZONE)
        today = datetime.combine(local_now.date(), self.delivery_time, LOCAL_ZONE)
        return today if local_now < today else today + timedelta(days=1)


def read_port(key: str, default: int) -> int:
    raw = os.getenv(key, str(default))
    if not raw.isdecimal() or not 1 <= int(raw) <= 65535:
        raise ValueError(f"{key} 必须是 1 到 65535 之间的端口。")
    return int(raw)
