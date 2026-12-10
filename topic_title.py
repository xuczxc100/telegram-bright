"""Generate a Forum topic 簡介 from the first message — never a copy."""

from __future__ import annotations

import re
from datetime import datetime
from zoneinfo import ZoneInfo

TOPIC_BRIEF_MAX = 20
TOPIC_TITLE_HARD = 128
TZ = ZoneInfo("Asia/Taipei")
STAMP_RE = re.compile(r"\s+\d{1,2}/\d{1,2}\s+\d{1,2}:\d{2}$")
PLACEHOLDER_TOPIC_RE = re.compile(
    r"^(?:新)?工作臺(?:\s+(?:\d{1,2}/\d{1,2}\s+)?\d{1,2}:\d{2})?$"
)


def topic_title_task_prompt(text: str) -> str:
    body = (text or "").strip()[:800]
    return (
        "### Task:\n"
        "把下面這則使用者第一則訊息，寫成 Telegram Forum 主題簡介（topic name）。\n"
        "規則：\n"
        "- 繁體中文\n"
        "- 一句話，8 到 20 字\n"
        "- 必須是簡介／摘要，說明這場要做什麼\n"
        "- 禁止複製原文，禁止截斷原文當標題\n"
        "- 不要標點收尾、不要引號、不要「主題：」前綴\n"
        "- 不要寫日期或時間，後面會另外加上\n"
        "- 只輸出簡介本身，不要解釋\n"
        "\n"
        "第一則訊息：\n"
        f"{body}\n"
    )


def topic_stamp(now: datetime | None = None) -> str:
    if now is None:
        when = datetime.now(TZ)
    elif now.tzinfo is None:
        when = now.replace(tzinfo=TZ)
    else:
        when = now.astimezone(TZ)
    return f"{when.month}/{when.day} {when.hour:02d}:{when.minute:02d}"


def strip_topic_stamp(title: str) -> str:
    return STAMP_RE.sub("", (title or "").strip()).strip()


def with_topic_stamp(title: str, now: datetime | None = None) -> str:
    brief = strip_topic_stamp(title)
    if not brief:
        return ""
    return f"{brief} {topic_stamp(now)}"[:TOPIC_TITLE_HARD]


def _compact(text: str) -> str:
    return re.sub(r"\s+", "", text or "")


def is_copy_title(title: str, source: str) -> bool:
    t = _compact(strip_topic_stamp(title))
    s = _compact(source)
    if not t or not s:
        return False
    if t == s:
        return True
    if len(t) >= 8 and (s.startswith(t) or t.startswith(s)):
        return True
    first = _compact((source or "").replace("\r", "\n").split("\n", 1)[0])
    if first and len(t) >= 8 and (first.startswith(t) or t.startswith(first)):
        return True
    return False


def sanitize_generated_topic_title(
    raw: str,
    source: str,
    *,
    now: datetime | None = None,
) -> str:
    line = ""
    for part in (raw or "").replace("\r", "\n").split("\n"):
        part = strip_topic_stamp(part.strip().strip("「」『』\"'`“”"))
        part = re.sub(r"^(主題|簡介|標題)[：:]\s*", "", part)
        part = re.sub(r"^[\-#>*·•\s]+", "", part)
        if part:
            line = part
            break
    if not line:
        return ""
    line = re.sub(r"\s+", " ", line).rstrip("。.．!！?？,，")
    if len(line) > TOPIC_BRIEF_MAX:
        line = line[:TOPIC_BRIEF_MAX].rstrip()
    if is_copy_title(line, source):
        return ""
    return with_topic_stamp(line, now)


def fallback_topic_title(kind: str = "文字", now: datetime | None = None) -> str:
    if kind and kind not in {"文字", "訊息"}:
        return with_topic_stamp(kind[:TOPIC_BRIEF_MAX], now)
    return ""


def is_placeholder_topic_name(name: str | None) -> bool:
    return bool(PLACEHOLDER_TOPIC_RE.match(strip_topic_stamp(name or "") or (name or "").strip()))


def should_auto_title_workspace(rec: dict | None) -> bool:
    if not rec:
        return False
    if rec.get("auto_title"):
        return True
    return is_placeholder_topic_name(rec.get("name"))
