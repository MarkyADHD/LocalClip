"""A Windows notification when clips are ready, or when a generation failed. Off switch: Settings > Notifications.

Nothing leaves the PC: Windows draws it. Clicking it opens the generation in the browser."""

from __future__ import annotations

import logging
import os
import subprocess
from pathlib import Path
from typing import Optional, Tuple
from xml.sax.saxutils import escape, quoteattr

from .config import get_config

logger = logging.getLogger(__name__)

APP_ID = "MarkyADHD.LocalClip"
LOGO = Path(__file__).resolve().parents[2] / "frontend" / "public" / "logo.png"
MIN_SECONDS = 60  # a quicker run finishes while the user is still looking at it

# The text comes in through the environment, never as part of the script: titles are strangers' words.
SCRIPT = """
[void][Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime]
[void][Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime]
$xml = New-Object Windows.Data.Xml.Dom.XmlDocument
$xml.LoadXml($env:LOCALCLIP_TOAST)
$toast = New-Object Windows.UI.Notifications.ToastNotification $xml
[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($env:LOCALCLIP_TOAST_APP).Show($toast)
"""


def message_for(status: str, title: Optional[str], result: Optional[dict]) -> Optional[Tuple[str, str]]:
    """(headline, text) for a run that just ended, or None when there is nothing to say (cancelled)."""
    title = title or "Your video"
    if status == "error":
        return "LocalClip couldn't finish", f"{title}. Open LocalClip to see why."
    if status != "completed" or not result or result.get("skipped"):
        return None
    if result.get("project_id"):
        return "Your long video is ready", title
    count = result.get("new_clips") or 0
    if not count:  # a Find more that added nothing, with the reason
        reason = result.get("message") or ""
        return None if reason == "Search cancelled" else ("No new clips", f"{title}. {reason}".strip()[:200])
    return f"{count} clip{'' if count == 1 else 's'} ready", title


def toast_xml(headline: str, text: str, link: str) -> str:
    return (
        f'<toast activationType="protocol" launch={quoteattr(link)}><visual><binding template="ToastGeneric">'
        f"<text>{escape(headline)}</text><text>{escape(text)}</text></binding></visual></toast>"
    )


def show(headline: str, text: str, path: str = "") -> bool:
    """Windows only. Never raises: a notification must not break a finished generation."""
    if os.name != "nt":
        return False
    try:
        import winreg

        # Gives the notification LocalClip's name and logo instead of PowerShell's.
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, rf"Software\Classes\AppUserModelId\{APP_ID}") as key:
            winreg.SetValueEx(key, "DisplayName", 0, winreg.REG_SZ, "LocalClip")
            winreg.SetValueEx(key, "IconUri", 0, winreg.REG_SZ, str(LOGO))
        subprocess.Popen(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", SCRIPT],
            env={**os.environ, "LOCALCLIP_TOAST": toast_xml(headline, text, get_config().app_base_url + path), "LOCALCLIP_TOAST_APP": APP_ID},
            creationflags=subprocess.CREATE_NO_WINDOW,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        return True
    except OSError as exc:
        logger.warning("Notification not shown: %r", exc)
        return False


async def run_ended(db, task_id: str, seconds: float, result: Optional[dict] = None) -> None:
    from sqlalchemy import text as sql

    if seconds < MIN_SECONDS:
        return
    try:
        row = (await db.execute(sql(
            "SELECT t.status, s.title, u.notify_on_completion FROM tasks t JOIN users u ON u.id = t.user_id"
            " LEFT JOIN sources s ON s.id = t.source_id WHERE t.id = :id"
        ), {"id": task_id})).first()
        message = message_for(row.status, row.title, result) if row and row.notify_on_completion else None
        if message:
            show(*message, path=f"/tasks/{task_id}")
    except Exception:
        logger.exception("Could not notify about task %s", task_id)
