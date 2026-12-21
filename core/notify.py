"""Optional, explicitly configured, outbound notifications. Never log tokens or URLs."""

import datetime as dt
import getpass
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.request
from email.message import EmailMessage
from urllib.parse import urlsplit

from . import settings

FILE = settings.BASE / "notify.conf"
CHANNELS = ("ntfy", "webhook", "discord", "telegram", "email")
LEVELS = ("info", "warning", "critical")


def validate(cfg):
    if (
        not isinstance(cfg, dict)
        or not isinstance(cfg.get("enabled", False), bool)
        or cfg.get("channel") not in CHANNELS
        or cfg.get("minimum", "warning") not in LEVELS
    ):
        raise ValueError("Unknown notification channel or severity")
    if cfg.get("quiet") and not re.fullmatch(
        r"(?:[01]\d|2[0-3])-(?:[01]\d|2[0-3])", cfg["quiet"]
    ):
        raise ValueError("Quiet hours should be HH-HH in host local time")
    if cfg["channel"] == "email":
        if not re.fullmatch(
            r"[A-Za-z0-9_+.][A-Za-z0-9_+.-]*@[A-Za-z0-9.-]+", cfg.get("recipient", "")
        ):
            raise ValueError("Invalid recipient")
    elif cfg["channel"] == "telegram":
        if not cfg.get("token") or not cfg.get("chat_id"):
            raise ValueError("Telegram needs token and chat_id")
    else:
        url = urlsplit(cfg.get("url", ""))
        if not url.hostname or url.scheme != "https" or url.username:
            raise ValueError(
                "Provide an HTTPS destination without embedded user credentials"
            )
    return cfg


def load():
    if not FILE.exists():
        return {}
    if FILE.is_symlink() or FILE.stat().st_mode & 0o077 or FILE.stat().st_uid != 0:
        raise ValueError("notify.conf must be a private root-owned file")
    return validate(json.loads(FILE.read_text()))


def summary(cfg):
    return {
        "enabled": bool(cfg.get("enabled")),
        "channel": cfg.get("channel", "none"),
        "minimum": cfg.get("minimum", "warning"),
        "quiet": cfg.get("quiet"),
    }


def proposal():
    if not sys.stdin.isatty():
        raise ValueError("Use a terminal for notification setup")
    channel = input("Channel (ntfy/webhook/discord/telegram/email): ").strip()
    if channel not in CHANNELS:
        raise ValueError("Invalid channel")
    cfg = {"channel": channel, "enabled": True}
    if channel == "email":
        cfg["recipient"] = input("Recipient: ").strip()
    elif channel == "telegram":
        cfg["token"] = getpass.getpass("Bot token: ")
        cfg["chat_id"] = input("Chat ID: ").strip()
    else:
        cfg["url"] = getpass.getpass(
            "HTTPS destination including topic or webhook path: "
        )
        if channel != "discord":
            cfg["token"] = getpass.getpass("Bearer token (optional): ")
    cfg["minimum"] = (
        input("Minimum severity (info/warning/critical) [warning]: ") or "warning"
    )
    cfg["quiet"] = input("Quiet hours (e.g. 22-07, empty for none): ")
    return validate(cfg)


def save(cfg, apply):
    if apply:
        with tempfile.NamedTemporaryFile(dir=FILE.parent, mode="w", delete=False) as f:
            json.dump(validate(cfg), f)
        os.replace(f.name, FILE)
    return summary(cfg)


def allowed(cfg, level, hour):
    if not cfg.get("enabled") or LEVELS.index(level) < LEVELS.index(
        cfg.get("minimum", "warning")
    ):
        return False
    if level == "critical" or not cfg.get("quiet"):
        return True
    start, end = map(int, cfg["quiet"].split("-"))
    return not (start <= hour < end if start <= end else hour >= start or hour < end)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def send(cfg, text):
    channel = cfg["channel"]
    try:
        if channel == "email":
            msg = EmailMessage()
            msg["To"] = cfg["recipient"]
            msg["Subject"] = "Homelab health update"
            msg.set_content(text)
            subprocess.run(
                ["sendmail", "-oi", "-t"],
                input=msg.as_bytes(),
                capture_output=True,
                check=True,
                timeout=8,
            )
            return
        headers = {"Content-Type": "application/json"}
        url = cfg.get("url")
        payload = {"message": text}
        if channel == "telegram":
            url = "https://api.telegram.org/bot" + cfg["token"] + "/sendMessage"
            payload = {"chat_id": cfg["chat_id"], "text": text}
        elif channel == "discord":
            payload = {"content": text, "allowed_mentions": {"parse": []}}
        elif cfg.get("token"):
            headers["Authorization"] = "Bearer " + cfg["token"]
        if channel == "ntfy":
            headers["Content-Type"] = "text/plain; charset=utf-8"
            body = text.encode()
        else:
            body = json.dumps(payload).encode()
        req = urllib.request.Request(url, data=body, headers=headers)
        with urllib.request.build_opener(NoRedirect()).open(req, timeout=8) as response:
            if not 200 <= response.status < 300:
                raise RuntimeError("unexpected response")
    except Exception:  # noqa: BLE001 - never expose credentials in transport errors
        raise RuntimeError(
            "Notification delivery failed; verify local channel settings"
        ) from None


def deliver(changes):
    cfg = load()
    hour = dt.datetime.now(dt.timezone.utc).astimezone().hour
    lines = [message for level, message in changes if allowed(cfg, level, hour)]
    if lines:
        send(cfg, "Homelab\n" + "\n".join(lines)[:1700])


def test(cfg, apply):
    if not cfg.get("enabled"):
        raise ValueError("Notifications are disabled")
    if apply:
        send(cfg, "Homelab CLI test notification")
    return ["Test sent" if apply else "Would send a test via " + cfg["channel"]]
