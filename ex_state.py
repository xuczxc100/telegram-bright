"""Per-user active slug state for Ex bot."""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Any

from ex_paths import PathSafetyError, atomic_write, validate_slug

_lock = threading.Lock()


def state_path() -> Path:
    return Path(os.environ.get("EX_ACTIVE_STATE", "/var/lib/cursor-ex/active_slugs.json"))


def _load() -> dict[str, Any]:
    p = state_path()
    try:
        if not p.exists():
            return {"users": {}}
        raw = p.read_text(encoding="utf-8").strip()
        if not raw:
            return {"users": {}}
        data = json.loads(raw)
    except (OSError, json.JSONDecodeError, PermissionError):
        return {"users": {}}
    if not isinstance(data, dict):
        return {"users": {}}
    data.setdefault("users", {})
    if not isinstance(data["users"], dict):
        data["users"] = {}
    return data


def _save(data: dict[str, Any]) -> None:
    path = state_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    atomic_write(path, json.dumps(data, ensure_ascii=False, indent=2), mode=0o600)


def user_key(bot_id: str | int, telegram_user_id: str | int) -> str:
    return f"{bot_id}:{telegram_user_id}"


def get_active_slug(bot_id: str | int, telegram_user_id: str | int) -> str | None:
    with _lock:
        rec = _load()["users"].get(user_key(bot_id, telegram_user_id)) or {}
        slug = rec.get("active_slug")
        return str(slug) if slug else None


def set_active_slug(bot_id: str | int, telegram_user_id: str | int, slug: str) -> str:
    s = validate_slug(slug)
    with _lock:
        data = _load()
        data["users"][user_key(bot_id, telegram_user_id)] = {"active_slug": s}
        _save(data)
    return s


def clear_active_slug(bot_id: str | int, telegram_user_id: str | int) -> None:
    with _lock:
        data = _load()
        data["users"].pop(user_key(bot_id, telegram_user_id), None)
        _save(data)
