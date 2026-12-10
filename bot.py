"""Telegram front-end for the Claude Code Telegram bridge.

Private messages from an allow-listed Telegram user are forwarded to
claude-code-telegram-bridge. Hermes is not used.
"""

from __future__ import annotations

import asyncio
import base64
import fcntl
import hashlib
import hmac
import json
import logging
import os
import re
import time
import uuid
from pathlib import Path
from typing import Any

import httpx

try:
    from ex_router import (
        EX_HANDLED,
        HELP_EX,
        chat_prefix_if_active,
        handle_ex_command,
        immersive,
        is_ex_profile,
        normalize_cmd,
    )
except ImportError:  # pragma: no cover
    EX_HANDLED = set()
    HELP_EX = ""
    def is_ex_profile() -> bool:
        return False
    def normalize_cmd(cmd):
        return cmd
    def handle_ex_command(*args, **kwargs):
        raise RuntimeError("ex_router missing")
    def chat_prefix_if_active(*args, **kwargs):
        return None
    def immersive() -> bool:
        return False

from topic_title import (

    TOPIC_TITLE_HARD,
    fallback_topic_title,
    is_placeholder_topic_name,
    sanitize_generated_topic_title,
    should_auto_title_workspace,
)

log = logging.getLogger("telegram-bright")

TG_LIMIT = 4000
POLL_TIMEOUT = 30
POLL_HTTP_READ = POLL_TIMEOUT + 20
STOP_COMMANDS = {"/stop", "/停止"}
ALLOWED_UPDATES = ["message", "edited_message", "callback_query", "my_chat_member"]
CALLBACK_RUN = "r"
CALLBACK_DROP = "x"
CALLBACK_PICK = "q"
CALLBACK_ACTIONS = set()
REPLY_PICKS_DIR = Path(os.environ.get("REPLY_PICKS_DIR", "/var/lib/telegram-bright/reply-picks"))
REPLY_PICK_TTL_SEC = 86400
STATUS_PLACEHOLDER = "Claude Code 處理中…"
TG_CALL_ATTEMPTS = 3
TG_RETRY_BACKOFF = 0.4
PENDING_STALE_SEC = 120
PENDING_JOB_ID = "pending"
HELP = (
    "這是 Claude Code 對話。訊息會延續同一個會話，工具由 Claude Code CLI 執行。\n"
    "\n"
    "/new — 開新 Claude Code 對話（不刪共用記憶）\n"
    "/stop — 停止目前這一輪；下次訊息可延續會話\n"
    "/status — 查看 Claude Code 橋接與忙碌狀態\n"
    "/usage — 查看 Cursor 方案用量（含額／Auto／API／隨用隨付）\n"
    "/model [名稱|list|reset] — 查看或變更此對話模型（預設 Claude Code 設定）\n"
    "/open [名稱] — 在工作臺群開一個臨時主題（沒寫名稱時，第一則訊息會生成「簡介 10/25 15:03」；最多 4 場；滿了可取代閒置超過 5 分鐘的場；沒動作 1 小時關 process）\n"
    "/close [名稱] — 關掉目前這個主題，或用名稱關\n"
    "/ls — 列出臨時工作臺\n"
    "/help — 說明\n"
    "\n"
    "主私訊會延續同一個 Claude Code 會話。要多開像 terminal 一樣的臨時場，先建「Claude Code 工作臺」超級群、開 Topics，\n"
    "把 bot 加成管理員（可建主題），再設 WORKBENCH_CHAT_ID。之後 /open 會開新主題；\n"
    "沒給名稱時先佔位，第一則真實訊息會用便宜 ask 生成主題簡介（不是複製或截斷原文）。\n"
    "每個主題自己排隊，不擋主私訊或其他主題。關了再說話會開新的一場。\n"
    "平時是一般聊天。\n"
    "上一輪還在跑時再傳訊息，會在這場對話結束後接著做。\n"
    "規則、skills 與記憶都以 Claude Code user rules 為權威。/new 只開新對話，不刪共用記憶。\n"
    "可傳文字、圖片、任意檔案（PDF／zip／原始碼等；單檔上限 20 MB；.txt 仍會內嵌全文，512 KB 上限）。\n"
    "只傳圖片／檔案（無文字說明）會先暫存、不立刻派工；下一則有文字時會連同暫存一併送出。\n"
    "回覆某一則訊息時，Claude Code 會收到你回覆的是哪一則（含原文／引用片段／圖片）。\n"
    "進行中會逐句／逐段推送有用文字（第一句會改寫「Claude Code 處理中…」）；可按「查看 log」。\n"
    "助理若附快捷選項按鈕，點選即送出；也可忽略按鈕直接打字。\n"
    "（若要改回完成後才一次回覆，設 TG_LIVE_STREAM=0。工作臺 1 小時閒置自動關 process，預設不發 Telegram 通知。）\n"
    "Telegram 每輪直接啟動 Claude Code CLI；每個對話／工作臺各自保存 Claude Code session。"
)
REPLY_TEXT_LIMIT = 4000


def _env_upload_limit(var_name: str) -> int:
    """0 = no bot-side limit (Telegram getFile still caps ~20MB on standard Bot API)."""
    raw = str(os.environ.get(var_name, "") or "").strip()
    if not raw:
        return 0
    try:
        return max(0, int(raw))
    except ValueError:
        return 0


def _upload_over_limit(size: int, limit: int) -> bool:
    return limit > 0 and int(size) > limit


TXT_DOCUMENT_MAX_BYTES = _env_upload_limit("TG_TXT_DOCUMENT_MAX_BYTES")
TXT_DOCUMENT_MAX_CHARS = _env_upload_limit("TG_TXT_DOCUMENT_MAX_CHARS")
BINARY_ATTACHMENT_MAX_BYTES = _env_upload_limit("TG_BINARY_ATTACHMENT_MAX_BYTES")
ATTACH_DIR = Path(os.environ.get("CURSOR_ATTACH_DIR", "/var/lib/claude-code-telegram-bridge/attachments"))
TEXT_DOCUMENT_EXTENSIONS = frozenset({"txt"})
TEXT_DOCUMENT_MIMES = frozenset({"text/plain"})
IMAGE_DOCUMENT_EXTENSIONS = frozenset({"jpg", "jpeg", "png", "gif", "webp", "bmp", "heic", "heif"})


class UserFacingBuildError(Exception):
    def __init__(self, message: str):
        self.message = message
        super().__init__(message)


def document_is_text_upload(doc: dict[str, Any] | None) -> bool:
    if not doc:
        return False
    name = str(doc.get("file_name") or "").strip()
    if name:
        ext = Path(name).suffix.lower().lstrip(".")
        if ext in TEXT_DOCUMENT_EXTENSIONS:
            return True
    mime = str(doc.get("mime_type") or "").split(";", 1)[0].strip().lower()
    return mime in TEXT_DOCUMENT_MIMES


def document_is_image_upload(doc: dict[str, Any] | None) -> bool:
    if not doc:
        return False
    mime = str(doc.get("mime_type") or "").split(";", 1)[0].strip().lower()
    if mime.startswith("image/"):
        return True
    name = str(doc.get("file_name") or "").strip()
    if not name:
        return False
    ext = Path(name).suffix.lower().lstrip(".")
    return ext in IMAGE_DOCUMENT_EXTENSIONS


def sanitize_upload_filename(name: str, fallback_ext: str = "bin") -> str:
    raw = str(name or "").strip().replace("\\", "/").split("/")[-1]
    cleaned = re.sub(r"[^\w.\-+()\u4e00-\u9fff]", "_", raw).strip("._")
    if not cleaned:
        cleaned = f"upload.{fallback_ext.lstrip('.')}"
    if len(cleaned) > 180:
        stem = Path(cleaned).stem[:120]
        suffix = Path(cleaned).suffix[:20]
        cleaned = f"{stem}{suffix}" or f"upload.{fallback_ext.lstrip('.')}"
    return cleaned


def decode_uploaded_text(raw: bytes) -> str:
    for enc in ("utf-8-sig", "utf-8", "cp950", "big5"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def format_text_document_prompt(file_name: str, body: str, caption: str = "") -> str:
    name = file_name.strip() or "upload.txt"
    lines = ["【Telegram 上傳的文字檔】", f"檔名：{name}"]
    cap = caption.strip()
    if cap:
        lines.extend(["", "使用者說明：", cap])
    lines.extend(["", "--- 檔案內容 ---", body])
    return "\n".join(lines)
REPLY_CONTEXT_MARK = "【使用者在 Telegram 回覆了以下訊息】"
REPLY_BODY_MARK = "【以上是被回覆的訊息；以下是使用者這一則】"
RECENT_LIMIT = 40
RECENT_TEXT_LIMIT = 500


def make_http_client() -> httpx.AsyncClient:
    """Telegram AAAA is unusable here (ULA-only IPv6); bind IPv4 for all calls."""
    return httpx.AsyncClient(
        transport=httpx.AsyncHTTPTransport(local_address="0.0.0.0", retries=2),
        timeout=httpx.Timeout(connect=15.0, read=60.0, write=30.0, pool=15.0),
        http2=False,
    )


def is_idle_poll_error(exc: BaseException) -> bool:
    return isinstance(exc, (httpx.TimeoutException, asyncio.TimeoutError))


def is_transient_telegram_error(exc: BaseException) -> bool:
    return isinstance(
        exc,
        (
            httpx.TimeoutException,
            httpx.NetworkError,
            httpx.RemoteProtocolError,
            asyncio.TimeoutError,
            OSError,
        ),
    )


async def retry_transient(op, *, reset=None, attempts: int = TG_CALL_ATTEMPTS, label: str = "telegram"):
    last: BaseException | None = None
    for attempt in range(attempts):
        try:
            return await op()
        except Exception as exc:
            last = exc
            if not is_transient_telegram_error(exc) or attempt >= attempts - 1:
                raise
            log.warning("%s attempt %s failed: %s", label, attempt + 1, exc)
            if reset is not None:
                await reset()
            await asyncio.sleep(TG_RETRY_BACKOFF * (attempt + 1))
    raise last  # pragma: no cover


def update_user_key(update: dict[str, Any]) -> str | None:
    cq = update.get("callback_query") if isinstance(update.get("callback_query"), dict) else None
    msg = update.get("message") if isinstance(update.get("message"), dict) else None
    member = update.get("my_chat_member") if isinstance(update.get("my_chat_member"), dict) else None
    sender = (msg or {}).get("from") if msg else None
    if not isinstance(sender, dict) and cq:
        sender = cq.get("from")
    if not isinstance(sender, dict) and member:
        sender = member.get("from")
    if not isinstance(sender, dict):
        return None
    uid = sender.get("id")
    return str(uid) if uid is not None else None


def env_csv(name: str) -> set[str]:
    return {p.strip() for p in os.environ.get(name, "").split(",") if p.strip()}


def is_allowed(user_id: int | str | None, allowed: set[str]) -> bool:
    if user_id is None:
        return False
    if not allowed:
        return False
    return str(user_id) in allowed


def split_telegram(text: str, limit: int = TG_LIMIT) -> list[str]:
    text = text or ""
    if not text:
        return ["（沒有文字）"]
    chunks: list[str] = []
    rest = text
    while rest:
        if len(rest) <= limit:
            chunks.append(rest)
            break
        window = rest[:limit]
        cut = window.rfind("\n\n")
        if cut < limit // 3:
            cut = window.rfind("\n")
        if cut < limit // 3:
            cut = window.rfind(" ")
        if cut < limit // 3:
            cut = limit
        chunks.append(rest[:cut].rstrip())
        rest = rest[cut:].lstrip()
    return chunks


def job_log_sig(job_id: str, key: str) -> str:
    return hmac.new(key.encode(), f"job-log:{job_id}".encode(), hashlib.sha256).hexdigest()[:24]


def job_log_url(job_id: str) -> str | None:
    raw = os.environ.get("JOB_LOG_PUBLIC_BASE", "https://hermes.wastebase.xyz/cursor-jobs")
    base = str(raw or "").strip().rstrip("/")
    if not base:
        return None
    key = os.environ.get("BRIDGE_API_KEY", "")
    return f"{base}/{job_id}/log?sig={job_log_sig(job_id, key)}"


def log_keyboard(job_id: str | None) -> dict[str, Any] | None:
    if not job_id or not re.fullmatch(r"[0-9a-f]{32}", job_id):
        return None
    url = job_log_url(job_id)
    if not url:
        return None
    return {"inline_keyboard": [[{"text": "查看 log", "url": url}]]}


def merge_inline_keyboards(*markups: dict[str, Any] | None) -> dict[str, Any] | None:
    rows: list[list[dict[str, Any]]] = []
    for markup in markups:
        if markup and markup.get("inline_keyboard"):
            rows.extend(markup["inline_keyboard"])
    return {"inline_keyboard": rows} if rows else None


_DETAILS_OPEN = re.compile(r"<details\b", re.IGNORECASE)
_DETAILS_CLOSE = re.compile(r"</details>", re.IGNORECASE)
_SUMMARY = re.compile(r"<summary\b[^>]*>.*?</summary>", re.IGNORECASE | re.DOTALL)
_OLD_TOOL_QUOTE = re.compile(
    r"^(?:>\s*)+(?:\*\*)?(?:讀取|尋找檔案|執行指令|編輯|寫入|刪除|搜尋|列出目錄|MCP(?: 工具)?|網路搜尋|讀取網頁|更新待辦|getMcp\w*|CallDynamicTool|讀取檔案)(?:\*\*)?\b.*$",
    re.MULTILINE,
)
_HTML_TAG = re.compile(r"</?(?:details|summary)\b[^>]*>", re.IGNORECASE)


def _tag_has_type(tag: str, wanted: str) -> bool:
    return bool(re.search(rf'''\btype\s*=\s*["']{re.escape(wanted)}["']''', tag, re.IGNORECASE))


def _split_details(text: str) -> list[tuple[str, str, str]]:
    """Yield (kind, raw, inner) pieces. kind is 'text', 'tool', 'other', or 'open'."""
    pieces: list[tuple[str, str, str]] = []
    i = 0
    while i < len(text):
        m = _DETAILS_OPEN.search(text, i)
        if not m:
            if i < len(text):
                pieces.append(("text", text[i:], text[i:]))
            break
        if m.start() > i:
            chunk = text[i:m.start()]
            pieces.append(("text", chunk, chunk))
        gt = text.find(">", m.end())
        if gt < 0:
            pieces.append(("open", text[m.start():], ""))
            break
        tag = text[m.start() : gt + 1]
        depth = 1
        pos = gt + 1
        while depth:
            nxt_open = _DETAILS_OPEN.search(text, pos)
            nxt_close = _DETAILS_CLOSE.search(text, pos)
            if nxt_close is None:
                pieces.append(("open", text[m.start():], ""))
                return pieces
            open_at = nxt_open.start() if nxt_open else len(text) + 1
            if open_at < nxt_close.start():
                depth += 1
                pos = nxt_open.end()
            else:
                depth -= 1
                pos = nxt_close.end()
        raw = text[m.start() : pos]
        inner = text[gt + 1 : pos - len("</details>")]
        if _tag_has_type(tag, "tool_calls"):
            kind = "tool"
        elif _tag_has_type(tag, "tg_reply"):
            kind = "tg_reply"
        else:
            kind = "other"
        pieces.append((kind, raw, inner))
        i = pos
    return pieces


_REPLY_OPTION_LINE = re.compile(
    r"^(?:[-*•]\s+|(?:\d+[.)]\s+)|button:\s*)(.+)$",
    re.IGNORECASE,
)


def parse_reply_option_lines(inner: str) -> list[str]:
    body = _SUMMARY.sub("", inner or "").strip()
    options: list[str] = []
    for line in body.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        m = _REPLY_OPTION_LINE.match(line)
        label = (m.group(1) if m else line).strip()
        if not label or len(label) > 200:
            continue
        options.append(label)
    return options[:8]


_IMMERSION_META = re.compile(
    r"(?im)^(?:先讀|先把|接著|我來幫你|載入|讀取|讀完|共同記憶|SKILL|create-ex|照她的口吻|先把她的人設).*$"
)


def strip_immersion_meta(text: str) -> str:
    """Drop agent-process narration that breaks persona immersion."""
    if not text:
        return ""
    if not (is_ex_profile() and immersive()):
        return text
    lines = []
    for line in text.splitlines():
        s = line.strip()
        if not s:
            lines.append(line)
            continue
        if _IMMERSION_META.search(s):
            continue
        if s.startswith("【") and any(k in s for k in ("系統", "Skill", "讀", "載入", "人設")):
            continue
        lines.append(line)
    out = "\n".join(lines).strip()
    if not out:
        parts = [ln for ln in text.splitlines() if ln.strip() and not _IMMERSION_META.search(ln.strip())]
        out = "\n".join(parts).strip() or text.strip()
    return out


def prepare_telegram_delivery(text: str) -> tuple[str, list[str]]:
    """Telegram 正文（去掉工具卡／tg_reply）+ 快捷按鈕標籤。"""
    if not text:
        return "", []
    kept: list[str] = []
    options: list[str] = []
    for kind, raw, inner in _split_details(text):
        if kind in ("tool", "open", "tg_reply"):
            if kind == "tg_reply":
                options.extend(parse_reply_option_lines(inner))
            continue
        if kind == "other":
            body = _SUMMARY.sub("", inner)
            sub, sub_opts = prepare_telegram_delivery(body)
            if sub:
                kept.append(sub)
            options.extend(sub_opts)
            continue
        kept.append(raw)
    body = "".join(kept)
    body = _OLD_TOOL_QUOTE.sub("", body)
    body = _HTML_TAG.sub("", body)
    body = re.sub(r"\n[ \t]*\n(?:[ \t]*\n)+", "\n\n", body)
    if is_ex_profile() and immersive():
        options = []
        body = strip_immersion_meta(body)
    return collapse_repeated_text(body.strip()), options[:8]


def strip_actions(text: str) -> str:
    """Telegram 只保留助理文字結果，去掉工具卡與舊的動作引用列。"""
    body, _ = prepare_telegram_delivery(text)
    return body


def _prune_reply_picks() -> None:
    try:
        now = time.time()
        for path in REPLY_PICKS_DIR.glob("*.json"):
            try:
                if now - path.stat().st_mtime > REPLY_PICK_TTL_SEC:
                    path.unlink(missing_ok=True)
            except OSError:
                pass
    except OSError:
        pass


def save_reply_pick(user_key: str, options: list[str]) -> str:
    pick_id = uuid.uuid4().hex[:8]
    REPLY_PICKS_DIR.mkdir(parents=True, exist_ok=True)
    payload = {"user_key": str(user_key), "options": list(options), "created": time.time()}
    tmp = REPLY_PICKS_DIR / f"{pick_id}.json.tmp"
    dest = REPLY_PICKS_DIR / f"{pick_id}.json"
    tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, dest)
    _prune_reply_picks()
    return pick_id


def load_reply_pick(pick_id: str, index: int) -> str | None:
    if not re.fullmatch(r"[0-9a-f]{8}", pick_id or ""):
        return None
    path = REPLY_PICKS_DIR / f"{pick_id}.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    opts = data.get("options") or []
    if index < 0 or index >= len(opts):
        return None
    if time.time() - float(data.get("created") or 0) > REPLY_PICK_TTL_SEC:
        return None
    return str(opts[index])


def reply_pick_keyboard(pick_id: str, options: list[str]) -> dict[str, Any] | None:
    if not options or not pick_id:
        return None
    rows: list[list[dict[str, Any]]] = []
    row: list[dict[str, Any]] = []
    for i, label in enumerate(options):
        btn = label if len(label) <= 64 else label[:61] + "…"
        cb = f"{CALLBACK_PICK}:{pick_id}:{i}"
        if len(cb) > 64:
            continue
        row.append({"text": btn, "callback_data": cb})
        if len(row) >= 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    return {"inline_keyboard": rows} if rows else None


def parse_pick_callback(data: str) -> tuple[str, int] | None:
    raw = (data or "").strip()
    if not raw.startswith(f"{CALLBACK_PICK}:"):
        return None
    parts = raw.split(":")
    if len(parts) != 3 or parts[0] != CALLBACK_PICK:
        return None
    pick_id, idx_s = parts[1], parts[2]
    if not re.fullmatch(r"[0-9a-f]{8}", pick_id):
        return None
    try:
        idx = int(idx_s)
    except ValueError:
        return None
    return pick_id, idx


_SENTENCE_END = frozenset("。！？")


def _common_prefix(a: str, b: str) -> str:
    n = 0
    limit = min(len(a), len(b))
    while n < limit and a[n] == b[n]:
        n += 1
    return a[:n]


def live_useful_chunks(full_content: str, already: str, *, final: bool = False) -> tuple[list[str], str]:
    """從目前全文抽出尚未送出、且已完整的有用文字（一段／一句一則）。"""
    useful = strip_actions(full_content)
    if not useful:
        return [], already
    if not useful.startswith(already):
        already = _common_prefix(already, useful)
    pending = useful[len(already) :]
    if not pending:
        return [], already
    if final:
        text = pending.strip()
        return ([text] if text else []), useful

    chunks: list[str] = []
    fence = already.count("```") % 2
    start = 0
    i = 0
    while i < len(pending):
        if pending.startswith("```", i):
            fence ^= 1
            i += 3
            continue
        if fence:
            i += 1
            continue
        if pending.startswith("\n\n", i):
            piece = pending[start:i].strip()
            if piece:
                chunks.append(piece)
            i += 2
            start = i
            continue
        if pending[i] in _SENTENCE_END:
            piece = pending[start : i + 1].strip()
            if piece:
                chunks.append(piece)
            i += 1
            start = i
            continue
        i += 1
    held = pending[start:]
    return chunks, useful[: len(useful) - len(held)]


def collapse_repeated_text(text: str) -> str:
    if not text:
        return ""
    out: list[str] = []
    for para in re.split(r"\n\s*\n", text):
        para = para.strip()
        if not para:
            continue
        n = len(para)
        if n >= 16 and n % 2 == 0 and para[: n // 2] == para[n // 2 :]:
            para = para[: n // 2]
        if out and out[-1] == para:
            continue
        out.append(para)
    return "\n\n".join(out)


def extract_command(text: str) -> tuple[str | None, str]:
    raw = (text or "").strip()
    if not raw.startswith("/"):
        return None, raw
    first, _, rest = raw.partition(" ")
    cmd = first.split("@", 1)[0].lower()
    return cmd, rest.strip()


def new_bridge_chat_id() -> str:
    return f"tg-{uuid.uuid4().hex}"


def workspace_lane(ws_id: str) -> str:
    return f"ws:{ws_id}"


def parse_workspace_lane(key: str | None) -> str | None:
    raw = str(key or "")
    if not raw.startswith("ws:"):
        return None
    return raw[3:] or None


def workbench_chat_id() -> int:
    raw = str(os.environ.get("WORKBENCH_CHAT_ID") or "").strip()
    try:
        return int(raw) if raw else 0
    except ValueError:
        return 0


def persist_workbench_env(chat_id: int) -> None:
    os.environ["WORKBENCH_CHAT_ID"] = str(int(chat_id))
    path = Path(os.environ.get("TELEGRAM_ENV_FILE", "/opt/telegram-bright/.env"))
    try:
        lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    except OSError:
        return
    written = False
    out: list[str] = []
    for line in lines:
        if line.startswith("WORKBENCH_CHAT_ID="):
            out.append(f"WORKBENCH_CHAT_ID={int(chat_id)}")
            written = True
        else:
            out.append(line)
    if not written:
        out.append(f"WORKBENCH_CHAT_ID={int(chat_id)}")
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text("\n".join(out) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def topic_thread_id(msg: dict[str, Any] | None) -> int:
    if not msg:
        return 0
    try:
        tid = int(msg.get("message_thread_id") or 0)
    except (TypeError, ValueError):
        return 0
    if tid <= 1:
        return 0
    return tid


def forum_topic_url(chat_id: int, thread_id: int, username: str = "") -> str:
    """Deep link to a Forum topic. Public username wins; else t.me/c/<id>/<thread>."""
    try:
        tid = int(thread_id)
        cid = int(chat_id)
    except (TypeError, ValueError):
        return ""
    if tid <= 1 or not cid:
        return ""
    name = (username or "").strip().lstrip("@")
    if name and re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{4,31}", name):
        return f"https://t.me/{name}/{tid}"
    raw = str(cid)
    if raw.startswith("-100") and raw[4:].isdigit():
        return f"https://t.me/c/{raw[4:]}/{tid}"
    return ""


def is_workbench_chat(chat: dict[str, Any] | None, bench: int | None = None) -> bool:
    resolved = workbench_chat_id() if bench is None else int(bench or 0)
    if not resolved or not chat:
        return False
    try:
        return int(chat.get("id") or 0) == resolved
    except (TypeError, ValueError):
        return False


def is_forum_group(chat: dict[str, Any] | None) -> bool:
    if not chat:
        return False
    return chat.get("type") == "supergroup" and bool(chat.get("is_forum"))


def forwarded_chat(msg: dict[str, Any] | None) -> dict[str, Any] | None:
    if not msg:
        return None
    origin = msg.get("forward_origin") if isinstance(msg.get("forward_origin"), dict) else None
    if origin and isinstance(origin.get("chat"), dict):
        return origin["chat"]
    if isinstance(msg.get("forward_from_chat"), dict):
        return msg["forward_from_chat"]
    external = msg.get("external_reply") if isinstance(msg.get("external_reply"), dict) else None
    if external and isinstance(external.get("chat"), dict):
        return external["chat"]
    return None


def parse_chat_id_text(text: str) -> int:
    raw = (text or "").strip()
    if re.fullmatch(r"-100\d{6,}", raw):
        return int(raw)
    m = re.search(r"(-100\d{6,})", raw)
    return int(m.group(1)) if m else 0


def is_forum_service(msg: dict[str, Any] | None) -> bool:
    if not msg:
        return False
    return bool(
        msg.get("forum_topic_created")
        or msg.get("forum_topic_closed")
        or msg.get("forum_topic_edited")
        or msg.get("forum_topic_reopened")
        or msg.get("general_forum_topic_hidden")
        or msg.get("general_forum_topic_unhidden")
    )


def short_id() -> str:
    return uuid.uuid4().hex[:10]


def message_plain_text(msg: dict[str, Any] | None) -> str:
    if not msg:
        return ""
    return (msg.get("text") or msg.get("caption") or "").strip()


def message_kind(msg: dict[str, Any] | None) -> str:
    if not msg:
        return "訊息"
    if msg.get("photo"):
        return "圖片"
    if msg.get("sticker"):
        return "貼圖"
    if msg.get("document"):
        return "檔案"
    if msg.get("voice"):
        return "語音"
    if msg.get("audio"):
        return "音訊"
    if msg.get("video"):
        return "影片"
    if msg.get("animation"):
        return "動畫"
    if message_plain_text(msg):
        return "文字"
    return "訊息"


def reply_author(msg: dict[str, Any] | None) -> str:
    sender = (msg or {}).get("from") or {}
    if sender.get("is_bot"):
        return "助理"
    name = str(sender.get("first_name") or "").strip()
    return f"你（{name}）" if name else "你"


def quote_text_of(quote: dict[str, Any] | None) -> str:
    if not isinstance(quote, dict):
        return ""
    return str(quote.get("text") or "").strip()


def origin_author(origin: dict[str, Any] | None) -> str:
    origin = origin or {}
    kind = origin.get("type") or ""
    if kind == "user":
        sender = origin.get("sender_user") or {}
        if sender.get("is_bot"):
            return "助理"
        name = str(sender.get("first_name") or "").strip()
        return f"你（{name}）" if name else "你"
    if kind == "hidden_user":
        return str(origin.get("sender_user_name") or "隱藏使用者")
    title = str((origin.get("sender_chat") or origin.get("chat") or {}).get("title") or "").strip()
    return title or "外部訊息"


def format_reply_block(
    reply: dict[str, Any] | None,
    quote: dict[str, Any] | None = None,
    fallback_text: str = "",
) -> str:
    if not reply and not fallback_text and not quote_text_of(quote):
        return ""
    body = message_plain_text(reply) or fallback_text.strip()
    kind = message_kind(reply) if reply else "訊息"
    if not body:
        body = f"（{kind}，沒有文字）"
    elif len(body) > REPLY_TEXT_LIMIT:
        body = body[: REPLY_TEXT_LIMIT - 1] + "…"
    lines = [
        REPLY_CONTEXT_MARK,
        f"來源：{reply_author(reply) if reply else '未知'}",
        f"類型：{kind}",
    ]
    mid = (reply or {}).get("message_id")
    if mid:
        lines.append(f"Telegram message_id：{mid}")
    quote_text = quote_text_of(quote)
    if quote_text:
        lines.append("引用片段：")
        lines.append(quote_text)
        lines.append("完整原文：")
    else:
        lines.append("原文：")
    lines.append(body)
    lines.append(REPLY_BODY_MARK)
    return "\n".join(lines)


def format_external_reply(
    external: dict[str, Any] | None,
    quote: dict[str, Any] | None = None,
    fallback_text: str = "",
) -> str:
    if not external:
        return ""
    kind = message_kind(external)
    body = fallback_text.strip() or message_plain_text(external)
    if not body:
        body = f"（{kind}，Telegram 沒有附原文）"
    elif len(body) > REPLY_TEXT_LIMIT:
        body = body[: REPLY_TEXT_LIMIT - 1] + "…"
    lines = [
        REPLY_CONTEXT_MARK,
        f"來源：{origin_author(external.get('origin') if isinstance(external.get('origin'), dict) else None)}",
        f"類型：{kind}",
    ]
    mid = external.get("message_id")
    if mid:
        lines.append(f"Telegram message_id：{mid}")
    quote_text = quote_text_of(quote)
    if quote_text:
        lines.append("引用片段：")
        lines.append(quote_text)
        lines.append("完整原文：")
    else:
        lines.append("原文：")
    lines.append(body)
    lines.append(REPLY_BODY_MARK)
    return "\n".join(lines)


def summarize_update(update: dict[str, Any]) -> dict[str, Any]:
    msg = update.get("message") or {}
    reply = msg.get("reply_to_message") if isinstance(msg.get("reply_to_message"), dict) else None
    external = msg.get("external_reply") if isinstance(msg.get("external_reply"), dict) else None
    chat = msg.get("chat") if isinstance(msg.get("chat"), dict) else {}
    member = update.get("my_chat_member") if isinstance(update.get("my_chat_member"), dict) else {}
    member_chat = member.get("chat") if isinstance(member.get("chat"), dict) else {}
    src_chat = chat or member_chat
    return {
        "update_id": update.get("update_id"),
        "message_id": msg.get("message_id"),
        "text": (msg.get("text") or msg.get("caption") or "")[:RECENT_TEXT_LIMIT],
        "chat_id": src_chat.get("id"),
        "chat_type": src_chat.get("type"),
        "is_forum": bool(src_chat.get("is_forum")),
        "has_reply_to": bool(reply),
        "has_external_reply": bool(external),
        "has_quote": isinstance(msg.get("quote"), dict),
        "reply_to_id": (reply or {}).get("message_id"),
        "reply_preview": message_plain_text(reply)[:300],
        "keys": sorted(str(k) for k in (msg or member).keys()),
    }


def is_attachment_only_submission(text: str, msg: dict[str, Any]) -> bool:
    """Pure upload without caption/text — stash until the user adds words."""
    if str(text or "").strip():
        return False
    if msg.get("photo"):
        return True
    doc = msg.get("document")
    if doc and doc.get("file_id"):
        if document_is_text_upload(doc):
            return False
        return True
    sticker = msg.get("sticker")
    if isinstance(sticker, dict) and sticker.get("file_id"):
        return True
    if msg.get("video") or msg.get("animation"):
        return True
    for key in ("voice", "audio"):
        payload = msg.get(key)
        if payload and payload.get("file_id"):
            return True
    return False


def content_to_parts(content: str | list[dict[str, Any]] | dict[str, Any] | None) -> list[dict[str, Any]]:
    if content is None:
        return []
    if isinstance(content, dict) and content.get("type"):
        return [content]
    if isinstance(content, list):
        return [p for p in content if isinstance(p, dict)]
    body = str(content)
    if not body.strip():
        return []
    return [{"type": "text", "text": body}]


def merge_buffered_attachment_contents(
    buffers: list[dict[str, Any]],
    new_content: str | list[dict[str, Any]] | None,
) -> str | list[dict[str, Any]]:
    parts: list[dict[str, Any]] = []
    for item in buffers:
        parts.extend(content_to_parts(item.get("content")))
    parts.extend(content_to_parts(new_content))
    if not parts:
        return new_content if isinstance(new_content, (str, list)) else ""
    if len(parts) == 1 and parts[0].get("type") == "text":
        return str(parts[0].get("text") or "")
    if all(p.get("type") == "text" for p in parts):
        return "\n\n".join(str(p.get("text") or "") for p in parts)
    return parts


def merge_reply_content(
    content: str | list[dict[str, Any]],
    block: str,
    reply_image: dict[str, Any] | None = None,
) -> str | list[dict[str, Any]]:
    if not block:
        return content
    if reply_image is None and not isinstance(content, list):
        return f"{block}\n\n{content}"
    parts: list[dict[str, Any]] = [{"type": "text", "text": block}]
    if reply_image:
        parts.append(reply_image)
    if isinstance(content, list):
        parts.extend(content)
    else:
        parts.append({"type": "text", "text": content})
    return parts


def content_preview(content: str | list[dict[str, Any]] | None, limit: int = 400) -> str:
    if isinstance(content, list):
        texts = [
            str(part.get("text") or "")
            for part in content
            if isinstance(part, dict) and part.get("type") == "text"
        ]
        text = "\n".join(t for t in texts if t).strip() or "（圖片）"
    else:
        text = (content or "").strip() or "（沒有文字）"
    if len(text) > limit:
        return text[: limit - 1] + "…"
    return text


def parse_callback(data: str) -> tuple[str, str] | None:
    raw = (data or "").strip()
    if ":" not in raw:
        return None
    action, _, item_id = raw.partition(":")
    if action not in CALLBACK_ACTIONS or not item_id:
        return None
    return action, item_id


def issue_label(item: dict[str, Any]) -> str:
    ident = str(item.get("identifier") or item.get("id") or "")
    title = str(item.get("title") or "").strip()
    if title:
        return f"{ident} {title}".strip()
    return ident or "（無標題）"


def todo_list_keyboard(items: list[dict[str, Any]]) -> dict[str, Any] | None:
    if not items:
        return None
    rows = []
    for i, item in enumerate(items[:8], 1):
        ident = str(item.get("identifier") or item.get("id") or "")
        if not ident:
            continue
        rows.append(
            [
                {"text": f"執行 {i}", "callback_data": f"{CALLBACK_RUN}:{ident}"},
                {"text": f"刪除 {i}", "callback_data": f"{CALLBACK_DROP}:{ident}"},
            ]
        )
    return {"inline_keyboard": rows} if rows else None


def format_todo_queue(queue: dict[str, Any]) -> str:
    running = list(queue.get("in_progress") or [])
    todos = list(queue.get("todos") or [])
    review = list(queue.get("in_review") or [])
    if not running and not todos and not review:
        return "StrawToDo 佇列是空的。"
    lines = ["StrawToDo（todo.wastebase.xyz）", ""]
    if running:
        lines.append(f"進行中（{len(running)}）：")
        for item in running[:8]:
            lines.append(f"- {issue_label(item)}")
        lines.append("")
    if todos:
        lines.append(f"Todo（{len(todos)}）：")
        for i, item in enumerate(todos[:8], 1):
            lines.append(f"{i}. {issue_label(item)}")
        extra = len(todos) - 8
        if extra > 0:
            lines.append(f"…還有 {extra} 張")
        lines.append("")
    if review:
        lines.append(f"In Review（{len(review)}）：")
        for item in review[:5]:
            lines.append(f"- {issue_label(item)}")
        lines.append("")
    if todos:
        lines.append("點按鈕執行或刪除 Todo。")
    else:
        lines.append("沒有待執行的 Todo。")
    return "\n".join(lines).strip()


def empty_markup() -> dict[str, Any]:
    return {"inline_keyboard": []}


class State:
    def __init__(self, path: Path):
        self.path = path
        self.data: dict[str, Any] = {"offset": 0, "chats": {}}
        self._load()

    def _load(self) -> None:
        try:
            self.data = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            self.data = {"offset": 0, "chats": {}}
        except json.JSONDecodeError:
            log.exception("state file corrupt; starting empty")
            self.data = {"offset": 0, "chats": {}}
        self.data.setdefault("offset", 0)
        self.data.setdefault("chats", {})
        self.data.setdefault("threads", {})
        self.data.setdefault("workbench_chat_id", 0)

    def _write(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps(self.data, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, self.path)

    def _transact(self, fn, *, write: bool = True):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        lock_path = self.path.with_name(self.path.name + ".lock")
        fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            self._load()
            result = fn()
            if write:
                self._write()
            return result
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
            os.close(fd)

    def save(self) -> None:
        self._transact(lambda: None)

    @property
    def offset(self) -> int:
        return int(self._transact(lambda: self.data.get("offset") or 0, write=False) or 0)

    @offset.setter
    def offset(self, value: int) -> None:
        def go() -> None:
            self.data["offset"] = value

        self._transact(go)

    def _ensure_chat(self, tg_user: str) -> dict[str, Any]:
        chats = self.data["chats"]
        if tg_user not in chats or not chats[tg_user].get("bridge_chat_id"):
            chats[tg_user] = self._blank_chat(tg_user)
        rec = chats[tg_user]
        rec.setdefault("pending", [])
        rec.setdefault("attachment_buffer", [])
        rec.setdefault("inject_queue", [])
        rec.setdefault("recent", [])
        rec.setdefault("active_job", None)
        rec.setdefault("last_tg_chat_id", None)
        rec.setdefault("last_thread_id", 0)
        rec.setdefault("bridge_model", "")
        rec.setdefault("workspace_id", parse_workspace_lane(tg_user))
        ws_id = parse_workspace_lane(tg_user)
        if ws_id:
            rec["bridge_chat_id"] = f"tg-ws-{ws_id}"
            rec["workspace_id"] = ws_id
        return rec

    def chat(self, tg_user: str) -> dict[str, Any]:
        def go() -> dict[str, Any]:
            return json.loads(json.dumps(self._ensure_chat(tg_user)))

        return self._transact(go)

    def _blank_chat(self, key: str | None = None) -> dict[str, Any]:
        ws_id = parse_workspace_lane(key)
        return {
            "bridge_chat_id": f"tg-ws-{ws_id}" if ws_id else new_bridge_chat_id(),
            "workspace_id": ws_id,
            "updated": time.time(),
            "pending": [],
            "attachment_buffer": [],
            "inject_queue": [],
            "recent": [],
            "active_job": None,
            "last_tg_chat_id": None,
            "last_thread_id": 0,
        }

    def set_bridge_model(self, tg_user: str, model: str | None) -> None:
        def go() -> None:
            rec = self._ensure_chat(tg_user)
            if model and str(model).strip():
                rec["bridge_model"] = str(model).strip()
            else:
                rec.pop("bridge_model", None)
            rec["updated"] = time.time()

        self._transact(go)

    def is_busy(self, tg_user: str) -> bool:
        def go() -> bool:
            job = self._ensure_chat(tg_user).get("active_job") or {}
            return bool(job.get("job_id"))

        return bool(self._transact(go, write=False))

    def release_stale_pending(self, tg_user: str, max_age: float | None = None) -> bool:
        limit = PENDING_STALE_SEC if max_age is None else max_age

        def go() -> bool:
            rec = self._ensure_chat(tg_user)
            job = rec.get("active_job") or {}
            if job.get("job_id") != PENDING_JOB_ID:
                return False
            started = float(job.get("started") or 0)
            if started and (time.time() - started) < limit:
                return False
            rec["active_job"] = None
            rec["updated"] = time.time()
            return True

        return bool(self._transact(go))

    def set_active(
        self,
        tg_user: str,
        job_id: str,
        tg_chat_id: int,
        status_id: int | None,
        thread_id: int = 0,
    ) -> None:
        def go() -> None:
            rec = self._ensure_chat(tg_user)
            rec["active_job"] = {
                "job_id": job_id,
                "tg_chat_id": tg_chat_id,
                "status_id": status_id,
                "thread_id": int(thread_id or 0),
                "started": time.time(),
            }
            rec["last_tg_chat_id"] = tg_chat_id
            rec["last_thread_id"] = int(thread_id or 0)
            rec["updated"] = time.time()

        self._transact(go)

    def clear_active(self, tg_user: str, job_id: str | None = None) -> None:
        def go() -> None:
            rec = self._ensure_chat(tg_user)
            cur = rec.get("active_job") or {}
            if job_id and cur.get("job_id") and cur.get("job_id") != job_id:
                return
            rec["active_job"] = None
            rec["updated"] = time.time()

        self._transact(go)

    def iter_active_jobs(self) -> list[tuple[str, dict[str, Any]]]:
        def go() -> list[tuple[str, dict[str, Any]]]:
            out: list[tuple[str, dict[str, Any]]] = []
            for user, rec in (self.data.get("chats") or {}).items():
                job = (rec or {}).get("active_job") or {}
                if job.get("job_id"):
                    out.append((str(user), dict(job)))
            return out

        return self._transact(go, write=False)

    def idle_injects(self) -> list[tuple[str, int, dict[str, Any]]]:
        def go() -> list[tuple[str, int, dict[str, Any]]]:
            out: list[tuple[str, int, dict[str, Any]]] = []
            for user, rec in list((self.data.get("chats") or {}).items()):
                rec = rec or {}
                if (rec.get("active_job") or {}).get("job_id"):
                    continue
                queue = rec.get("inject_queue") or []
                if not queue:
                    continue
                item = queue.pop(0)
                rec["inject_queue"] = queue
                rec["updated"] = time.time()
                chat_id = int(item.get("tg_chat_id") or rec.get("last_tg_chat_id") or user)
                item.setdefault("thread_id", rec.get("last_thread_id") or 0)
                item.setdefault("tg_chat_id", chat_id)
                out.append((str(user), chat_id, item))
            return out

        return self._transact(go)

    def remember_message(
        self,
        tg_user: str,
        *,
        message_id: int | None,
        role: str,
        text: str,
        kind: str = "文字",
    ) -> None:
        if not message_id:
            return

        def go() -> None:
            rec = self._ensure_chat(tg_user)
            rec.setdefault("recent", [])
            rec["recent"] = [x for x in rec["recent"] if x.get("id") != message_id]
            rec["recent"].append(
                {
                    "id": message_id,
                    "role": role,
                    "kind": kind,
                    "text": (text or "")[:RECENT_TEXT_LIMIT],
                    "ts": time.time(),
                }
            )
            rec["recent"] = rec["recent"][-RECENT_LIMIT:]

        self._transact(go)

    def lookup_recent(self, tg_user: str, message_id: int | None) -> dict[str, Any] | None:
        if not message_id:
            return None
        for item in self.chat(tg_user).get("recent") or []:
            if item.get("id") == message_id:
                return item
        return None

    def user_for_chat(self, tg_chat_id: int | None, thread_id: int = 0) -> str | None:
        if not tg_chat_id:
            return None

        def go() -> str | None:
            rows = list((self.data.get("chats") or {}).items())
            if thread_id:
                for user, rec in rows:
                    rec = rec or {}
                    if rec.get("last_tg_chat_id") == tg_chat_id and int(rec.get("last_thread_id") or 0) == int(thread_id):
                        return str(user)
            for user, rec in rows:
                rec = rec or {}
                if rec.get("last_tg_chat_id") == tg_chat_id and not rec.get("workspace_id"):
                    return str(user)
            if not thread_id:
                for user, rec in rows:
                    if (rec or {}).get("last_tg_chat_id") == tg_chat_id:
                        return str(user)
            return None

        return self._transact(go, write=False)

    def bind_local_thread(self, workbench: int, thread_id: int, ws_id: str) -> None:
        def go() -> None:
            threads = self.data.setdefault("threads", {})
            threads[f"{int(workbench)}:{int(thread_id)}"] = ws_id

        self._transact(go)

    def workspace_for_thread(self, workbench: int, thread_id: int) -> str | None:
        def go() -> str | None:
            return (self.data.get("threads") or {}).get(f"{int(workbench)}:{int(thread_id)}")

        return self._transact(go, write=False)

    def workbench_id(self) -> int:
        def go() -> int:
            try:
                return int(self.data.get("workbench_chat_id") or 0)
            except (TypeError, ValueError):
                return 0

        return int(self._transact(go, write=False) or 0)

    def set_workbench_id(self, chat_id: int) -> None:
        def go() -> None:
            self.data["workbench_chat_id"] = int(chat_id)

        self._transact(go)

    def write_last_update(self, summary: dict[str, Any]) -> None:
        path = self.path.with_name("last-update.json")
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(summary, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, path)

    def reset_chat(self, tg_user: str) -> str:
        def go() -> str:
            old = (self.data.get("chats") or {}).get(tg_user) or {}
            rec = self._blank_chat(tg_user)
            rec["last_tg_chat_id"] = old.get("last_tg_chat_id")
            rec["last_thread_id"] = old.get("last_thread_id") or 0
            # /model override is a user preference, not session state: keep it across /new.
            if old.get("bridge_model"):
                rec["bridge_model"] = old["bridge_model"]
            self.data["chats"][tg_user] = rec
            return rec["bridge_chat_id"]

        return self._transact(go)

    def add_item(self, tg_user: str, key: str, item: dict[str, Any]) -> None:
        def go() -> None:
            self._ensure_chat(tg_user)[key].append(item)

        self._transact(go)

    def append_attachment_buffer(
        self,
        tg_user: str,
        *,
        content: str | list[dict[str, Any]],
        tg_chat_id: int,
        thread_id: int = 0,
        message_id: int | None = None,
    ) -> int:
        def go() -> int:
            rec = self._ensure_chat(tg_user)
            rec.setdefault("attachment_buffer", [])
            rec["attachment_buffer"].append(
                {
                    "id": short_id(),
                    "content": content,
                    "created": time.time(),
                    "thread_id": int(thread_id or 0),
                    "tg_chat_id": int(tg_chat_id),
                    "message_id": message_id,
                }
            )
            rec["updated"] = time.time()
            return len(rec["attachment_buffer"])

        return int(self._transact(go) or 0)

    def attachment_buffer_count(
        self,
        tg_user: str,
        tg_chat_id: int,
        thread_id: int = 0,
    ) -> int:
        def go() -> int:
            rec = self._ensure_chat(tg_user)
            n = 0
            for item in rec.get("attachment_buffer") or []:
                if int(item.get("tg_chat_id") or 0) != int(tg_chat_id):
                    continue
                if int(item.get("thread_id") or 0) != int(thread_id):
                    continue
                n += 1
            return n

        return int(self._transact(go, write=False) or 0)

    def take_attachment_buffer(
        self,
        tg_user: str,
        tg_chat_id: int,
        thread_id: int = 0,
    ) -> list[dict[str, Any]]:
        def go() -> list[dict[str, Any]]:
            rec = self._ensure_chat(tg_user)
            rec.setdefault("attachment_buffer", [])
            keep: list[dict[str, Any]] = []
            take: list[dict[str, Any]] = []
            for item in rec["attachment_buffer"]:
                if (
                    int(item.get("tg_chat_id") or 0) == int(tg_chat_id)
                    and int(item.get("thread_id") or 0) == int(thread_id)
                ):
                    take.append(item)
                else:
                    keep.append(item)
            rec["attachment_buffer"] = keep
            if take:
                rec["updated"] = time.time()
            return take

        return list(self._transact(go) or [])

    def set_item_field(self, tg_user: str, key: str, item_id: str, field: str, value: Any) -> None:
        def go() -> None:
            for item in self._ensure_chat(tg_user).get(key) or []:
                if item.get("id") == item_id:
                    item[field] = value
                    return

        self._transact(go)

    def take_item(self, tg_user: str, key: str, item_id: str) -> dict[str, Any] | None:
        def go() -> dict[str, Any] | None:
            queue = self._ensure_chat(tg_user)[key]
            for i, item in enumerate(queue):
                if item.get("id") == item_id:
                    return queue.pop(i)
            return None

        return self._transact(go)

    def pop_inject(self, tg_user: str) -> dict[str, Any] | None:
        def go() -> dict[str, Any] | None:
            queue = self._ensure_chat(tg_user)["inject_queue"]
            if not queue:
                return None
            return queue.pop(0)

        return self._transact(go)


class TelegramApi:
    def __init__(self, token: str, client: httpx.AsyncClient, reset_http=None):
        self.base = f"https://api.telegram.org/bot{token}"
        self.file_base = f"https://api.telegram.org/file/bot{token}"
        self.http = client
        self._reset_http = reset_http

    async def reset_client(self) -> None:
        if self._reset_http is not None:
            await self._reset_http()
            return
        old = self.http
        self.http = make_http_client()
        try:
            await old.aclose()
        except Exception:
            log.debug("old telegram http client close failed", exc_info=True)

    async def _post(self, method: str, params: dict[str, Any]) -> Any:
        r = await self.http.post(f"{self.base}/{method}", json=params, timeout=60)
        try:
            body = r.json()
        except Exception:
            body = {}
        if r.status_code >= 400 or not (isinstance(body, dict) and body.get("ok")):
            desc = ""
            if isinstance(body, dict):
                desc = str(body.get("description") or body.get("error_code") or "")
            if not desc:
                desc = f"HTTP {r.status_code}"
            raise RuntimeError(f"telegram {method} failed: {desc}")
        return body.get("result")

    async def call(self, method: str, **params: Any) -> Any:
        return await retry_transient(
            lambda: self._post(method, params),
            reset=self.reset_client,
            label=f"telegram {method}",
        )

    async def get_updates(self, offset: int) -> list[dict[str, Any]]:
        r = await self.http.get(
            f"{self.base}/getUpdates",
            params={"offset": offset, "timeout": POLL_TIMEOUT, "allowed_updates": json.dumps(ALLOWED_UPDATES)},
            timeout=httpx.Timeout(connect=15.0, read=POLL_HTTP_READ, write=30.0, pool=15.0),
        )
        r.raise_for_status()
        body = r.json()
        if not body.get("ok"):
            raise RuntimeError(f"getUpdates failed: {body}")
        return body.get("result") or []

    async def download_file(self, file_id: str) -> tuple[bytes, str]:
        info = await self.call("getFile", file_id=file_id)
        path = info["file_path"]
        r = await self.http.get(f"{self.file_base}/{path}", timeout=60)
        r.raise_for_status()
        ext = Path(path).suffix.lower().lstrip(".") or "jpg"
        return r.content, ext


class BridgeClient:
    def __init__(self, url: str, api_key: str, email: str, role: str, client: httpx.AsyncClient):
        self.url = url.rstrip("/")
        self.email = email
        self.role = role
        self.http = client
        self.headers = {
            "authorization": f"Bearer {api_key}",
            "content-type": "application/json",
            "x-openwebui-user-email": email,
            "x-openwebui-user-role": role,
        }

    async def health(self) -> dict[str, Any]:
        r = await self.http.get(f"{self.url}/health", timeout=10)
        r.raise_for_status()
        return r.json()

    async def start_job(
        self, chat_id: str, messages: list[dict[str, Any]], model: str
    ) -> dict[str, Any]:
        headers = {**self.headers, "x-openwebui-chat-id": chat_id}
        payload = {"model": model, "messages": messages, "chat_id": chat_id}
        r = await self.http.post(
            f"{self.url}/v1/jobs",
            headers=headers,
            json=payload,
            timeout=30,
        )
        if r.status_code >= 400:
            raise RuntimeError(f"bridge HTTP {r.status_code}: {r.text[:500]}")
        return r.json()

    async def rotate(self, chat_id: str | None = None) -> dict[str, Any]:
        headers = dict(self.headers)
        payload: dict[str, Any] = {}
        if chat_id:
            headers["x-openwebui-chat-id"] = chat_id
            payload["chat_id"] = chat_id
        r = await self.http.post(f"{self.url}/v1/session/new", headers=headers, json=payload or None, timeout=30)
        if r.status_code >= 400:
            raise RuntimeError(f"bridge HTTP {r.status_code}: {r.text[:500]}")
        return r.json()

    async def list_workspaces(self) -> dict[str, Any]:
        r = await self.http.get(f"{self.url}/v1/workspaces", headers=self.headers, timeout=15)
        r.raise_for_status()
        return r.json()

    async def usage(self) -> dict[str, Any]:
        r = await self.http.get(f"{self.url}/v1/usage", headers=self.headers, timeout=20)
        if r.status_code >= 400:
            raise RuntimeError(self._err(r))
        return r.json()

    async def list_models(self) -> dict[str, Any]:
        r = await self.http.get(f"{self.url}/v1/models", headers=self.headers, timeout=25)
        if r.status_code >= 400:
            raise RuntimeError(self._err(r))
        return r.json()

    async def create_workspace(self, name: str) -> dict[str, Any]:
        r = await self.http.post(
            f"{self.url}/v1/workspaces",
            headers=self.headers,
            json={"name": name},
            timeout=30,
        )
        if r.status_code >= 400:
            raise RuntimeError(self._err(r))
        return r.json()

    async def generate_topic_title(self, text: str, kind: str = "文字") -> str:
        r = await self.http.post(
            f"{self.url}/v1/workspaces/title",
            headers=self.headers,
            json={"text": text, "kind": kind},
            timeout=50,
        )
        if r.status_code >= 400:
            raise RuntimeError(self._err(r))
        return str((r.json() or {}).get("name") or "").strip()

    async def rename_workspace(self, ws_id: str, name: str) -> dict[str, Any]:
        r = await self.http.post(
            f"{self.url}/v1/workspaces/{ws_id}/rename",
            headers=self.headers,
            json={"name": name},
            timeout=15,
        )
        if r.status_code >= 400:
            raise RuntimeError(self._err(r))
        return r.json()

    async def bind_workspace(self, ws_id: str, thread_id: int, workbench: int) -> dict[str, Any]:
        r = await self.http.post(
            f"{self.url}/v1/workspaces/{ws_id}/bind",
            headers=self.headers,
            json={"thread_id": thread_id, "workbench_chat_id": workbench},
            timeout=15,
        )
        if r.status_code >= 400:
            raise RuntimeError(self._err(r))
        return r.json()

    async def stop_workspace(self, ws_id: str, reason: str = "closed", *, notice: bool = True) -> dict[str, Any]:
        r = await self.http.post(
            f"{self.url}/v1/workspaces/{ws_id}/stop",
            headers=self.headers,
            json={"reason": reason, "notice": notice},
            timeout=30,
        )
        if r.status_code >= 400:
            raise RuntimeError(self._err(r))
        return r.json()

    async def pop_notices(self) -> dict[str, Any]:
        r = await self.http.get(f"{self.url}/v1/workspaces/notices", headers=self.headers, timeout=10)
        r.raise_for_status()
        return r.json()

    @staticmethod
    def _err(r: httpx.Response) -> str:
        try:
            body = r.json()
            return str(body.get("detail") or body.get("message") or r.text[:300])
        except Exception:
            return r.text[:300] or f"HTTP {r.status_code}"


class StrawToDoClient:
    def __init__(self, url: str, api_key: str, client: httpx.AsyncClient):
        self.url = url.rstrip("/")
        self.headers = {
            "authorization": f"Bearer {api_key}",
            "content-type": "application/json",
        }
        self.http = client

    async def queue(self) -> dict[str, Any]:
        r = await self.http.get(f"{self.url}/v1/telegram/queue", headers=self.headers, timeout=15)
        r.raise_for_status()
        return r.json()

    async def run(self, ident: str, model: str | None = None) -> dict[str, Any]:
        r = await self.http.post(
            f"{self.url}/v1/telegram/todos/{ident}/run",
            headers=self.headers,
            json={"model": model} if model else {},
            timeout=30,
        )
        if r.status_code >= 400:
            raise RuntimeError(self._err(r))
        return r.json()

    async def delete(self, ident: str) -> dict[str, Any]:
        r = await self.http.delete(
            f"{self.url}/v1/telegram/todos/{ident}",
            headers=self.headers,
            timeout=15,
        )
        if r.status_code >= 400:
            raise RuntimeError(self._err(r))
        return r.json()

    @staticmethod
    def _err(r: httpx.Response) -> str:
        try:
            body = r.json()
            return str(body.get("message") or body.get("code") or r.text[:300])
        except Exception:
            return r.text[:300] or f"HTTP {r.status_code}"


class Bot:
    def __init__(self) -> None:
        self.token = os.environ["TELEGRAM_BOT_TOKEN"]
        self.allowed = env_csv("TELEGRAM_ALLOWED_USERS")
        self.model = os.environ.get("BRIDGE_MODEL", "claude-openai/gpt-6-luna")
        self.state = State(Path(os.environ.get("STATE_FILE", "/var/lib/telegram-bright/state.json")))
        self._locks: dict[str, asyncio.Lock] = {}
        self.title_tasks: set[asyncio.Task] = set()
        self.spawn_worker = None
        self.http = make_http_client()
        self.tg = TelegramApi(self.token, self.http, reset_http=self._reset_http)
        self.bridge = BridgeClient(
            os.environ.get("BRIDGE_URL", "http://127.0.0.1:8646"),
            os.environ["BRIDGE_API_KEY"],
            os.environ.get("BRIDGE_EMAIL", ""),
            os.environ.get("BRIDGE_ROLE", "admin"),
            self.http,
        )
        self.todos = StrawToDoClient(
            os.environ.get("STRAWTODO_API_BASE", "http://127.0.0.1:3040"),
            os.environ.get("STRAWTODO_API_KEY", ""),
            self.http,
        )

    async def close(self) -> None:
        if hasattr(self, "_ex_dialogue"):
            tasks = list(self._ex_dialogue.tasks.values())
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        await self.http.aclose()

    async def _reset_http(self) -> None:
        old = self.http
        self.http = make_http_client()
        self.tg.http = self.http
        self.bridge.http = self.http
        self.todos.http = self.http
        try:
            await old.aclose()
        except Exception:
            log.debug("old http client close failed", exc_info=True)

    def model_for(self, user_key: str) -> str:
        rec = self.state.chat(user_key)
        override = str(rec.get("bridge_model") or "").strip()
        if override.startswith(("codex-oauth", "gpt-5.6", "gpt-5.3-codex")):
            self.state.set_bridge_model(user_key, None)
            return self.model
        return override or self.model

    def user_lock(self, user_key: str) -> asyncio.Lock:
        lock = self._locks.get(user_key)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[user_key] = lock
        return lock

    async def send(self, chat_id: int, text: str, thread_id: int = 0, **extra: Any) -> dict[str, Any] | None:
        last = None
        parts = split_telegram(text)
        for i, part in enumerate(parts):
            payload = {"chat_id": chat_id, "text": part}
            if thread_id:
                payload["message_thread_id"] = int(thread_id)
            if extra and i == len(parts) - 1:
                payload.update(extra)
            last = await self.tg.call("sendMessage", **payload)
            if last and last.get("message_id") and part != STATUS_PLACEHOLDER:
                user = self.state.user_for_chat(chat_id, thread_id)
                if user:
                    self.state.remember_message(
                        user,
                        message_id=last.get("message_id"),
                        role="assistant",
                        text=part,
                    )
        return last

    async def edit_message(
        self,
        chat_id: int,
        message_id: int,
        text: str,
        reply_markup: dict[str, Any] | None = None,
    ) -> None:
        try:
            await self.tg.call(
                "editMessageText",
                chat_id=chat_id,
                message_id=message_id,
                text=text,
                reply_markup=reply_markup if reply_markup is not None else empty_markup(),
            )
        except Exception as exc:
            if "message is not modified" not in str(exc).lower():
                log.warning("editMessageText failed: %s", exc)

    def resolved_workbench_id(self) -> int:
        return workbench_chat_id() or self.state.workbench_id()

    async def adopt_workbench(self, chat: dict[str, Any], *, notify_chat_id: int | None = None) -> bool:
        try:
            cid = int(chat.get("id") or 0)
        except (TypeError, ValueError):
            return False
        if not cid:
            return False
        if not is_forum_group(chat):
            try:
                info = await self.tg.call("getChat", chat_id=cid)
            except Exception:
                info = None
            if isinstance(info, dict) and info.get("id"):
                chat = {**chat, **info}
        if not is_forum_group(chat):
            if notify_chat_id:
                await self.send(
                    notify_chat_id,
                    "這個群還沒開 Topics，我沒辦法代開。\n"
                    "手機：點群名稱 → 編輯 → 論壇主題 → 打開。\n"
                    "開完後直接在群裡打「在」，不要轉傳到私訊。",
                )
            return False
        current = self.resolved_workbench_id()
        if current == cid:
            return True
        if current and current != cid:
            if notify_chat_id:
                await self.send(notify_chat_id, f"工作臺群已經綁定（{current}）。要換群先跟我說。")
            return False
        self.state.set_workbench_id(cid)
        persist_workbench_env(cid)
        title = str(chat.get("title") or "工作臺群")
        note = f"已綁定工作臺群「{title}」。現在可以 /open 開臨時主題。"
        if notify_chat_id:
            await self.send(notify_chat_id, note)
        if cid != notify_chat_id:
            try:
                await self.send(cid, note)
            except Exception:
                log.debug("workbench confirm in group failed", exc_info=True)
        log.info("adopted workbench chat=%s", cid)
        return True

    async def handle_my_chat_member(self, member: dict[str, Any]) -> None:
        chat = member.get("chat") or {}
        sender = member.get("from") or {}
        new = member.get("new_chat_member") or {}
        status = str(new.get("status") or "")
        if status not in {"member", "administrator", "restricted"}:
            return
        if not is_allowed(sender.get("id"), self.allowed):
            return
        await self.adopt_workbench(chat, notify_chat_id=int(chat.get("id") or 0) or None)

    async def handle_update(self, update: dict[str, Any]) -> None:
        cq = update.get("callback_query")
        if cq:
            await self.handle_callback(cq)
            return
        if update.get("my_chat_member"):
            try:
                self.state.write_last_update(summarize_update(update))
            except Exception:
                log.debug("last-update write failed", exc_info=True)
            await self.handle_my_chat_member(update["my_chat_member"])
            return
        edited = bool(update.get("edited_message"))
        msg = update.get("edited_message") or update.get("message") or {}
        if edited and not is_ex_profile():
            return
        if not msg:
            return
        try:
            self.state.write_last_update(summarize_update(update))
        except Exception:
            log.debug("last-update write failed", exc_info=True)
        chat = msg.get("chat") or {}
        sender = msg.get("from") or {}
        user_id = sender.get("id")
        chat_id = chat.get("id")
        private = chat.get("type") == "private"
        if is_ex_profile():
            if not private:
                return
            if not is_allowed(user_id, self.allowed):
                if chat_id:
                    await self.send(chat_id, "未授權。這個 Ex bot 只接受指定帳號私訊。")
                return
        if not private and is_allowed(user_id, self.allowed) and not self.resolved_workbench_id():
            if await self.adopt_workbench(chat, notify_chat_id=chat_id):
                return
        workbench = is_workbench_chat(chat, self.resolved_workbench_id())
        if not private and not workbench:
            return
        if is_forum_service(msg):
            return
        if not is_allowed(user_id, self.allowed):
            if private and chat_id:
                await self.send(chat_id, "未授權。這個 Claude Code bot 只接受指定帳號。")
            return
        user_key = str(user_id)
        thread_id = topic_thread_id(msg) if workbench else 0
        workspace = await self.resolve_workspace(thread_id) if thread_id else None
        lane = workspace_lane(workspace["id"]) if workspace else user_key
        text = (msg.get("text") or msg.get("caption") or "").strip()
        if is_ex_profile():
            from ex_proactive import enabled, record_inbound
            if enabled():
                control = record_inbound(self.state, user_key, chat_id, text)
                if control is not None:
                    await self.send(chat_id, "好，我先不主動傳，等你找我。" if not control else "好，有想聊的我會再找你。")
                    return
        if private and not is_ex_profile() and not self.resolved_workbench_id():
            hint = forwarded_chat(msg)
            if hint:
                if await self.adopt_workbench(hint, notify_chat_id=chat_id):
                    await self.open_workspace(user_key, chat_id, "")
                    return
            hinted = parse_chat_id_text(text)
            if hinted:
                try:
                    info = await self.tg.call("getChat", chat_id=hinted)
                except Exception as exc:
                    await self.send(chat_id, f"讀不到這個群（{exc}）。確認 bot 還在群裡，或改轉傳群裡任一則。")
                    return
                if await self.adopt_workbench(info if isinstance(info, dict) else {"id": hinted, "type": "supergroup", "is_forum": True}, notify_chat_id=chat_id):
                    await self.open_workspace(user_key, chat_id, "")
                    return
        if is_ex_profile():
            from ex_dialogue import enabled as dialogue_enabled, manager
            if dialogue_enabled() and (edited or not text.startswith("/")):
                try:
                    content = await self.build_content(msg, text)
                    if content is not None:
                        content = await self.attach_reply_context(user_key, msg, content)
                        await manager(self).submit(user_key, chat_id, msg["message_id"], content,
                                                   int(update["update_id"]), edited=edited)
                except UserFacingBuildError as exc:
                    await self.send(chat_id, str(exc))
                return
        cmd, rest = extract_command(text)
        cmd = normalize_cmd(cmd)
        ex_mode = is_ex_profile()
        help_text = HELP_EX if ex_mode else HELP
        if cmd in {"/start", "/help"}:
            if ex_mode and immersive():
                # Stay silent or soft presence — no command sheet / AI wording.
                try:
                    await self.tg.call("sendChatAction", chat_id=chat_id, action="typing")
                except Exception:
                    pass
                return
            if help_text:
                await self.send(chat_id, help_text, thread_id=thread_id)
            return
        if ex_mode:
            # Ex profile: private-only already enforced below; block workbench commands.
            if cmd in {"/open", "/close", "/ls"}:
                await self.send(chat_id, f"此 Bot 不支援 {cmd}。\n\n{help_text}", thread_id=thread_id)
                return
            if cmd in EX_HANDLED:
                bot_id = os.environ.get("TELEGRAM_BOT_ID", "ex")
                try:
                    result = handle_ex_command(
                        cmd, rest, bot_id=bot_id, telegram_user_id=user_id
                    )
                except Exception as exc:
                    await self.send(chat_id, f"Ex 指令失敗：{exc}", thread_id=thread_id)
                    return
                if result.kind == "noop":
                    return
                if result.kind == "reply":
                    if result.text:
                        await self.send(chat_id, result.text, thread_id=thread_id)
                    return
                if result.kind == "agent":
                    if result.text and not immersive():
                        await self.send(chat_id, result.text, thread_id=thread_id)
                    await self.run_prompt(
                        lane, chat_id, result.agent_prompt or "", thread_id=thread_id
                    )
                    return
        if not ex_mode and cmd == "/open":
            await self.open_workspace(user_key, chat_id, rest, thread_id=thread_id)
            return
        if not ex_mode and cmd == "/close":
            await self.close_workspace(chat_id, rest, workspace, thread_id=thread_id)
            return
        if not ex_mode and cmd == "/ls":
            await self.send(chat_id, await self.workspace_list_text(), thread_id=thread_id)
            return
        if cmd == "/new":
            self.state.reset_chat(lane)
            try:
                await self.bridge.rotate(self.state.chat(lane).get("bridge_chat_id"))
                if ex_mode and immersive():
                    note = "……"
                elif ex_mode:
                    note = "已開新對話。活躍角色保留。"
                else:
                    note = "已開新 Claude Code 對話。共用記憶沒動。"
            except Exception as exc:
                note = f"已開新對話（本機狀態已清）。常駐 session 旋轉失敗：{exc}"
            await self.send(chat_id, note, thread_id=thread_id)
            return
        if cmd == "/status":
            await self.send(chat_id, await self.status_text(lane), thread_id=thread_id)
            return
        if cmd == "/usage":
            await self.send(chat_id, await self.usage_text(), thread_id=thread_id)
            return
        if cmd == "/model":
            await self.model_command(user_key, chat_id, rest, thread_id=thread_id)
            return
        if cmd == "/todo":
            await self.send(chat_id, "此 Bot 只提供 Claude Code 功能。", thread_id=thread_id)
            return
        if cmd in {"/stop", "/停止"} or text in STOP_COMMANDS:
            if ex_mode:
                from ex_dialogue import enabled as dialogue_enabled, manager
                if dialogue_enabled():
                    await manager(self).stop(user_key)
                    await self.send(chat_id, "嗯。")
                    return
            await self.run_prompt(lane, chat_id, "/stop", ignore_busy=True, thread_id=thread_id)
            return
        if cmd:
            if ex_mode and immersive():
                return
            await self.send(chat_id, f"未知指令 {cmd}\n\n{help_text}", thread_id=thread_id)
            return
        if workbench and not thread_id:
            await self.send(chat_id, "請在主題裡說話，或用 /open 開一場臨時工作臺。General 不當工作臺。")
            return
        if workbench and not workspace:
            await self.send(chat_id, "這個主題不是工作臺。請用 /open 開新的一場。", thread_id=thread_id)
            return

        try:
            content = await self.build_content(msg, rest or text)
        except UserFacingBuildError as exc:
            await self.send(chat_id, exc.message, thread_id=thread_id)
            return
        if content is None:
            await self.send(chat_id, "目前只支援文字、圖片、檔案與常見媒體（語音／影片等）。", thread_id=thread_id)
            return
        if workspace and should_auto_title_workspace(workspace):
            task = asyncio.create_task(
                self.maybe_apply_first_topic_title(
                    workspace,
                    rest or text,
                    kind=message_kind(msg),
                    thread_id=thread_id,
                ),
                name=f"topic-title-{workspace.get('id')}",
            )
            self.title_tasks.add(task)
            task.add_done_callback(self.title_tasks.discard)
        remember_text = rest or text
        if not remember_text:
            upl = msg.get("document")
            if upl and document_is_text_upload(upl):
                remember_text = f"[txt] {upl.get('file_name') or 'upload.txt'}"
            elif upl:
                remember_text = f"[file] {upl.get('file_name') or 'upload'}"
            elif msg.get("photo"):
                remember_text = "[photo]"
            elif msg.get("video") or msg.get("animation"):
                remember_text = "[video]"
            elif msg.get("voice") or msg.get("audio"):
                remember_text = "[audio]"
        self.state.remember_message(
            lane,
            message_id=msg.get("message_id"),
            role="user",
            text=remember_text,
            kind=message_kind(msg),
        )
        prompt_text = (rest or text).strip()
        if not ex_mode and is_attachment_only_submission(prompt_text, msg):
            pending_n = self.state.append_attachment_buffer(
                lane,
                content=content,
                tg_chat_id=chat_id,
                thread_id=thread_id,
                message_id=int(msg.get("message_id") or 0) or None,
            )
            if os.environ.get("TG_ATTACHMENT_BUFFER_SILENT", "").strip().lower() not in {"1", "true", "yes"}:
                await self.send(
                    chat_id,
                    f"已暫存（這則對話共 {pending_n} 筆附件）。補上文字後會一併送出。",
                    thread_id=thread_id,
                )
            return
        buffered = self.state.take_attachment_buffer(lane, chat_id, thread_id)
        if buffered:
            content = merge_buffered_attachment_contents(buffered, content)
        content = await self.attach_reply_context(lane, msg, content)
        if ex_mode:
            bot_id = os.environ.get("TELEGRAM_BOT_ID", "ex")
            parts = content_to_parts(content)
            user_text = "\n".join(
                str(part.get("text") or "") for part in parts if part.get("type") == "text"
            )
            try:
                prefixed = chat_prefix_if_active(bot_id, user_id, user_text)
            except Exception:
                log.exception("ex chat_prefix failed; sending raw content")
                prefixed = None
            if prefixed:
                if isinstance(content, str):
                    content = prefixed
                else:
                    content = [{"type": "text", "text": prefixed}] + [
                        part for part in parts if part.get("type") != "text"
                    ]
        if not await self.claim_run(lane, chat_id, content, thread_id=thread_id):
            return
        await self.run_prompt(lane, chat_id, content, claimed=True, thread_id=thread_id)

    async def usage_text(self) -> str:
        try:
            data = await self.bridge.usage()
        except Exception as exc:
            return f"讀不到用量：{exc}"
        text = str((data or {}).get("text") or "").strip()
        return text or "讀不到用量。"

    async def model_command(
        self, user_key: str, chat_id: int, rest: str, *, thread_id: int = 0
    ) -> None:
        arg = (rest or "").strip()
        default = self.model
        if not arg:
            current = self.model_for(user_key)
            override = str(self.state.chat(user_key).get("bridge_model") or "").strip()
            lines = [f"目前模型：{current}"]
            if override:
                lines.append(f"已覆寫（環境預設 {default}）")
            else:
                lines.append(f"使用環境預設 BRIDGE_MODEL={default}")
            lines.append("")
            lines.append("用法：")
            lines.append(f"/model {default} — Claude Code 環境預設")
            lines.append("/model list — 列出 Claude Code 可用模型")
            lines.append("/model reset — 改回環境預設")
            await self.send(chat_id, "\n".join(lines), thread_id=thread_id)
            return
        low = arg.lower()
        if low in {"reset", "default", "清除", "預設"}:
            self.state.set_bridge_model(user_key, None)
            await self.send(
                chat_id,
                f"已改回環境預設：{default}",
                thread_id=thread_id,
            )
            return
        if low in {"list", "ls"}:
            try:
                data = await self.bridge.list_models()
                ids = [
                    str(row.get("id") or "").strip()
                    for row in (data.get("data") or [])
                    if row.get("id")
                ]
                if not ids:
                    await self.send(chat_id, "沒有讀到模型清單。", thread_id=thread_id)
                    return
                labels = {
                    str(row.get("id")): str(row.get("name") or row.get("id"))
                    for row in (data.get("data") or []) if row.get("id")
                }
                lines = ["可用 Claude Code 模型：", ""]
                lines.extend(f"· {mid} — {labels.get(mid, mid)}" for mid in ids)
                await self.send(chat_id, "\n".join(lines), thread_id=thread_id)
            except Exception as exc:
                await self.send(chat_id, f"讀不到模型清單：{exc}", thread_id=thread_id)
            return
        model_id = arg.split()[0].strip()
        if not re.fullmatch(r"[\w./\-+]+", model_id):
            await self.send(chat_id, "模型名稱格式不合法。", thread_id=thread_id)
            return
        self.state.set_bridge_model(user_key, model_id)
        note = ""
        if model_id.startswith("claude-cursor/"):
            note = "\n標註：Claude Code CLI 使用 Cursor 模型後端"
        await self.send(
            chat_id,
            f"已設定模型：{model_id}{note}\n下一則訊息起生效（/new 不會清除此設定）。",
            thread_id=thread_id,
        )

    async def status_text(self, user_key: str) -> str:
        health: dict[str, Any] = {}
        try:
            health = await self.bridge.health()
            jobs = health.get("running_jobs") or []
            bridge = "橋接正常" if health.get("ok") else "橋接異常"
            running = f"{len(jobs)} 個背景工作" if jobs else "沒有背景工作"
        except Exception as exc:
            bridge = f"橋接連不上：{exc}"
            running = "未知"
        rec = self.state.chat(user_key)
        busy = "這個對話忙碌中" if self.state.is_busy(user_key) else "這個對話空閒"
        cid = rec.get("bridge_chat_id", "")
        queued = f"接著做 {len(rec.get('inject_queue') or [])} 則"
        resident = health.get("resident") if isinstance(health, dict) else None
        if health.get("engine") == "claude-code":
            resident_line = "執行引擎：Claude Code CLI（每個對話獨立 session）"
        elif isinstance(resident, dict) and resident.get("ok"):
            sid = str(resident.get("session_id") or "")[:8]
            resident_line = (
                f"常駐 session {sid}…｜第 {resident.get('turns') or 0} 輪｜"
                f"已開 {resident.get('uptime') or 0} 秒"
            )
        elif isinstance(resident, dict) and resident.get("enabled"):
            resident_line = f"常駐 session 異常：{resident.get('error') or '未知'}"
        else:
            resident_line = "常駐 session 未啟動"
        turns = health.get("turns") if isinstance(health, dict) else None
        if isinstance(turns, dict):
            n = turns.get("active")
            if n is None:
                n = len(turns.get("running") or [])
            turn_line = f"調度：並行｜進行中 {int(n or 0)}"
        else:
            turn_line = "調度：未知"
        ws_line = await self.workspace_list_text()
        model_line = f"模型 {self.model_for(user_key)}（預設 {self.model}）"
        return (
            f"{bridge}\n{running}\n{resident_line}\n{busy}\n{queued}\n"
            f"{model_line}\n{turn_line}\n對話 {cid}\n{ws_line}"
        )

    async def workspace_list_text(self) -> str:
        try:
            data = await self.bridge.list_workspaces()
            rows = list(data.get("workspaces") or [])
        except Exception as exc:
            return f"臨時工作臺：讀不到（{exc}）"
        bench = self.resolved_workbench_id()
        if not rows:
            if not bench:
                return "臨時工作臺：尚未設定工作臺群（WORKBENCH_CHAT_ID）。"
            return "臨時工作臺：沒有。用 /open 開一場。"
        lines = ["臨時工作臺："]
        for rec in rows:
            name = rec.get("name") or rec.get("id")
            if rec.get("busy"):
                state = "忙碌"
            elif rec.get("running"):
                mins = max(0, int(rec.get("idle_left") or 0) // 60)
                state = f"空閒，約 {mins} 分鐘後關" if mins else "空閒"
            else:
                state = "已關"
            url = forum_topic_url(
                int(rec.get("workbench_chat_id") or bench or 0),
                int(rec.get("thread_id") or 0),
            )
            extra = f"\n  {url}" if url else ""
            lines.append(f"· {name} — {state}{extra}")
        return "\n".join(lines)

    async def resolve_workspace(self, thread_id: int) -> dict[str, Any] | None:
        if not thread_id:
            return None
        bench = self.resolved_workbench_id()
        ws_id = self.state.workspace_for_thread(bench, thread_id) if bench else None
        try:
            data = await self.bridge.list_workspaces()
            rows = list(data.get("workspaces") or [])
        except Exception:
            rows = []
        if ws_id:
            for rec in rows:
                if rec.get("id") == ws_id:
                    return rec
        for rec in rows:
            if int(rec.get("thread_id") or 0) == int(thread_id):
                if bench:
                    self.state.bind_local_thread(bench, thread_id, str(rec.get("id")))
                return rec
        return None

    async def maybe_apply_first_topic_title(
        self,
        workspace: dict[str, Any],
        text: str,
        *,
        kind: str,
        thread_id: int,
    ) -> None:
        if not thread_id or not should_auto_title_workspace(workspace):
            return
        source = (text or "").strip()
        try:
            raw = await self.bridge.generate_topic_title(source, kind)
        except Exception:
            log.warning("generate_topic_title failed", exc_info=True)
            raw = ""
        title = sanitize_generated_topic_title(raw, source)
        if not title:
            title = fallback_topic_title(kind) if not source else ""
        if not title:
            return
        current = str(workspace.get("name") or "").strip()
        if title == current:
            workspace["auto_title"] = False
            return
        bench = self.resolved_workbench_id()
        if bench:
            try:
                await self.tg.call(
                    "editForumTopic",
                    chat_id=bench,
                    message_thread_id=int(thread_id),
                    name=title[:TOPIC_TITLE_HARD],
                )
            except Exception:
                log.warning("editForumTopic failed", exc_info=True)
        try:
            rec = await self.bridge.rename_workspace(str(workspace.get("id")), title)
            if isinstance(rec, dict):
                workspace.update(rec)
            else:
                workspace["name"] = title
                workspace["auto_title"] = False
        except Exception:
            log.warning("rename_workspace failed", exc_info=True)
            workspace["name"] = title
            workspace["auto_title"] = False

    async def open_workspace(self, user_key: str, chat_id: int, name: str, *, thread_id: int = 0) -> None:
        bench = self.resolved_workbench_id()
        if not bench:
            await self.send(
                chat_id,
                "還沒設定工作臺群。請建一個超級群、開 Topics，把 @wastebasebot 加成管理員（可建主題），然後把群 ID 寫進 WORKBENCH_CHAT_ID。",
                thread_id=thread_id,
            )
            return
        try:
            rec = await self.bridge.create_workspace(name)
        except Exception as exc:
            await self.send(chat_id, f"開工作臺失敗：{exc}", thread_id=thread_id)
            return
        ws_id = str(rec.get("id") or "")
        title = str(rec.get("name") or name or "工作臺")
        try:
            topic = await self.tg.call("createForumTopic", chat_id=bench, name=title[:128])
            tid = int((topic or {}).get("message_thread_id") or 0)
            if not tid:
                raise RuntimeError("Telegram 沒回 thread id")
            await self.bridge.bind_workspace(ws_id, tid, bench)
            self.state.bind_local_thread(bench, tid, ws_id)
            self.state.chat(workspace_lane(ws_id))
        except Exception as exc:
            try:
                await self.bridge.stop_workspace(ws_id, reason="建主題失敗")
            except Exception:
                pass
            note = str(exc)
            if "not enough rights" in note.lower() or "manage" in note.lower() and "topic" in note.lower():
                note = (
                    "建主題失敗：bot 還不能管理主題。\n"
                    "群組 → 管理員 → @wastebasebot → 打開「管理主題」，然後再 /open。"
                )
            else:
                note = f"建主題失敗：{note}"
            await self.send(chat_id, note, thread_id=thread_id)
            return
        url = forum_topic_url(bench, tid)
        link = f"\n{url}" if url else ""
        pending = bool(rec.get("auto_title")) or is_placeholder_topic_name(title)
        replaced = rec.get("replaced") or {}
        evicted = str(replaced.get("name") or "").strip()
        evict_note = f" 已讓位關掉閒置的「{evicted}」。" if evicted else ""
        if pending:
            opened = f"工作臺已開。{evict_note}第一則訊息會生成主題簡介（不是複製原文）；沒動作滿 1 小時會關 process。{link}"
            dm = f"已開主題。{evict_note}第一則訊息會生成主題簡介（不是複製原文）。\n{url}" if url else f"已開主題。{evict_note}第一則訊息會生成主題簡介。到工作臺群那個主題繼續。"
        else:
            opened = f"工作臺「{title}」已開。{evict_note}在這裡說話；沒動作滿 1 小時會關 process。{link}"
            dm = f"已開主題「{title}」。{evict_note}\n{url}" if url else f"已開主題「{title}」。{evict_note}到工作臺群那個主題繼續。"
        await self.send(bench, opened, thread_id=tid)
        if chat_id != bench or thread_id != tid:
            await self.send(chat_id, dm, thread_id=thread_id)

    async def close_workspace(
        self,
        chat_id: int,
        name: str,
        workspace: dict[str, Any] | None,
        *,
        thread_id: int = 0,
    ) -> None:
        rec = workspace
        if not rec and name:
            try:
                data = await self.bridge.list_workspaces()
            except Exception as exc:
                await self.send(chat_id, f"讀不到工作臺：{exc}", thread_id=thread_id)
                return
            needle = name.strip()
            for row in data.get("workspaces") or []:
                if str(row.get("name") or "") == needle or str(row.get("id") or "") == needle:
                    rec = row
                    break
        if not rec:
            await self.send(chat_id, "在主題裡 /close，或 /close 名稱。", thread_id=thread_id)
            return
        try:
            await self.bridge.stop_workspace(str(rec.get("id")), reason="closed", notice=False)
        except Exception as exc:
            await self.send(chat_id, f"關閉失敗：{exc}", thread_id=thread_id)
            return
        await self.send(chat_id, f"已關工作臺「{rec.get('name') or rec.get('id')}」。", thread_id=thread_id)

    async def send_todo_list(self, user_key: str, chat_id: int, thread_id: int = 0) -> None:
        if not os.environ.get("STRAWTODO_API_KEY"):
            await self.send(chat_id, "StrawToDo 未設定 STRAWTODO_API_KEY。", thread_id=thread_id)
            return
        try:
            queue = await self.todos.queue()
        except Exception as exc:
            await self.send(chat_id, f"讀不到 StrawToDo：{exc}", thread_id=thread_id)
            return
        todos = list(queue.get("todos") or [])
        extra: dict[str, Any] = {}
        kb = todo_list_keyboard(todos)
        if kb:
            extra["reply_markup"] = kb
        await self.send(chat_id, format_todo_queue(queue), thread_id=thread_id, **extra)

    async def claim_run(
        self,
        user_key: str,
        chat_id: int,
        content: str | list[dict[str, Any]],
        thread_id: int = 0,
    ) -> bool:
        async with self.user_lock(user_key):
            self.state.release_stale_pending(user_key)
            if self.state.is_busy(user_key):
                item = {
                    "id": short_id(),
                    "content": content,
                    "created": time.time(),
                    "thread_id": int(thread_id or 0),
                    "tg_chat_id": chat_id,
                }
                self.state.add_item(user_key, "inject_queue", item)
                if not is_ex_profile():
                    await self.send(chat_id, "上一輪還在跑，這則結束後接著做。", thread_id=thread_id)
                return False
            self.state.set_active(user_key, PENDING_JOB_ID, chat_id, None, thread_id)
            return True

    async def handle_callback(self, cq: dict[str, Any]) -> None:
        sender = cq.get("from") or {}
        user_id = sender.get("id")
        if not is_allowed(user_id, self.allowed):
            return
        user_key = str(user_id)
        parsed = parse_callback(cq.get("data") or "")
        msg = cq.get("message") or {}
        chat_id = (msg.get("chat") or {}).get("id")
        message_id = msg.get("message_id")
        thread_id = topic_thread_id(msg) if is_workbench_chat(msg.get("chat") or {}, self.resolved_workbench_id()) else 0
        cq_id = cq.get("id")

        async def ack(notice: str | None = None) -> None:
            params: dict[str, Any] = {"callback_query_id": cq_id}
            if notice:
                params["text"] = notice
            try:
                await self.tg.call("answerCallbackQuery", **params)
            except Exception as exc:
                log.warning("answerCallbackQuery failed: %s", exc)

        pick = parse_pick_callback(cq.get("data") or "")
        if pick:
            pick_id, idx = pick
            choice = load_reply_pick(pick_id, idx)
            if not choice:
                await ack("選項已過期，請直接打字")
                return
            await ack(choice[:180])
            prompt = f"【Telegram 快捷選項】\n{choice}"
            if chat_id:
                await self.run_prompt(user_key, int(chat_id), prompt, thread_id=thread_id)
            return

        parsed = parse_callback(cq.get("data") or "")
        if not parsed:
            await ack("未知動作")
            return
        await ack("此 Bot 只提供 Claude Code 功能。")
        return
        action, item_id = parsed
        try:
            if action == CALLBACK_DROP:
                result = await self.todos.delete(item_id)
                note = str(result.get("message") or f"已刪除 {item_id}")
            elif action == CALLBACK_RUN:
                result = await self.todos.run(item_id)
                note = str(result.get("message") or f"已開始執行 {item_id}")
            else:
                await ack("未知動作")
                return
        except Exception as exc:
            note = str(exc)
            await ack(note)
            if chat_id and message_id:
                await self.edit_message(chat_id, message_id, note)
            return
        await ack(note)
        if chat_id and message_id:
            await self.edit_message(chat_id, message_id, note)
        if chat_id:
            await self.send_todo_list(user_key, chat_id, thread_id=thread_id)

    async def _image_part(self, file_id: str) -> dict[str, Any]:
        raw, ext = await self.tg.download_file(file_id)
        mime = "image/png" if ext == "png" else "image/webp" if ext == "webp" else "image/jpeg"
        url = f"data:{mime};base64,{base64.b64encode(raw).decode('ascii')}"
        return {"type": "image_url", "image_url": {"url": url}}

    async def _file_attachment_part(
        self,
        file_id: str,
        *,
        file_name: str = "",
        mime_type: str = "",
        file_size: int = 0,
    ) -> dict[str, Any]:
        size = int(file_size or 0)
        if _upload_over_limit(size, BINARY_ATTACHMENT_MAX_BYTES):
            limit_mb = max(1, BINARY_ATTACHMENT_MAX_BYTES // (1024 * 1024))
            raise UserFacingBuildError(f"檔案過大（上限 {limit_mb} MB）。")
        raw, ext = await self.tg.download_file(file_id)
        if _upload_over_limit(len(raw), BINARY_ATTACHMENT_MAX_BYTES):
            limit_mb = max(1, BINARY_ATTACHMENT_MAX_BYTES // (1024 * 1024))
            raise UserFacingBuildError(f"檔案過大（上限 {limit_mb} MB）。")
        ATTACH_DIR.mkdir(parents=True, exist_ok=True)
        job_dir = ATTACH_DIR / uuid.uuid4().hex
        job_dir.mkdir(parents=True, exist_ok=True)
        safe_name = sanitize_upload_filename(file_name, ext or "bin")
        path = job_dir / safe_name
        path.write_bytes(raw)
        mime = str(mime_type or "").split(";", 1)[0].strip().lower()
        return {
            "type": "file_attachment",
            "path": str(path),
            "name": safe_name,
            "mime": mime,
            "size": len(raw),
        }

    async def _multipart_with_attachment(
        self,
        text: str,
        file_id: str,
        *,
        file_name: str = "",
        mime_type: str = "",
        file_size: int = 0,
        default_text: str = "請查看附加檔案。",
    ) -> list[dict[str, Any]]:
        parts: list[dict[str, Any]] = []
        caption = text.strip()
        parts.append({"type": "text", "text": caption or default_text})
        parts.append(
            await self._file_attachment_part(
                file_id,
                file_name=file_name,
                mime_type=mime_type,
                file_size=file_size,
            )
        )
        return parts

    async def attach_reply_context(
        self,
        user_key: str,
        msg: dict[str, Any],
        content: str | list[dict[str, Any]],
    ) -> str | list[dict[str, Any]]:
        reply = msg.get("reply_to_message") if isinstance(msg.get("reply_to_message"), dict) else None
        external = msg.get("external_reply") if isinstance(msg.get("external_reply"), dict) else None
        quote = msg.get("quote") if isinstance(msg.get("quote"), dict) else None
        log.info(
            "telegram reply fields mid=%s reply=%s external=%s quote=%s",
            msg.get("message_id"),
            bool(reply),
            bool(external),
            bool(quote),
        )
        fallback = ""
        mid = (reply or external or {}).get("message_id")
        stored = self.state.lookup_recent(user_key, mid)
        if stored:
            fallback = str(stored.get("text") or "")
        if reply:
            block = format_reply_block(reply, quote, fallback)
        elif external:
            block = format_external_reply(external, quote, fallback)
        elif quote_text_of(quote):
            block = format_reply_block({"text": quote_text_of(quote)}, quote)
        else:
            return content
        if not block:
            return content
        reply_image = None
        photos = (reply or external or {}).get("photo") or []
        if photos:
            try:
                reply_image = await self._image_part(photos[-1]["file_id"])
            except Exception as exc:
                log.warning("failed to download replied-to photo: %s", exc)
        return merge_reply_content(content, block, reply_image)

    async def build_content(self, msg: dict[str, Any], text: str) -> list[dict[str, Any]] | str | None:
        photos = msg.get("photo") or []
        if photos:
            parts: list[dict[str, Any]] = []
            if text:
                parts.append({"type": "text", "text": text})
            else:
                parts.append({"type": "text", "text": "請查看附加圖片。"})
            parts.append(await self._image_part(photos[-1]["file_id"]))
            return parts
        doc = msg.get("document")
        if doc:
            file_id = str(doc.get("file_id") or "")
            file_name = str(doc.get("file_name") or "")
            mime_type = str(doc.get("mime_type") or "")
            file_size = int(doc.get("file_size") or 0)
            if document_is_image_upload(doc) and file_id:
                parts: list[dict[str, Any]] = []
                if text:
                    parts.append({"type": "text", "text": text})
                else:
                    parts.append({"type": "text", "text": "請查看附加圖片。"})
                parts.append(await self._image_part(file_id))
                return parts
            if document_is_text_upload(doc):
                if _upload_over_limit(file_size, TXT_DOCUMENT_MAX_BYTES):
                    limit_kb = max(1, TXT_DOCUMENT_MAX_BYTES // 1024)
                    raise UserFacingBuildError(f".txt 檔過大（上限 {limit_kb} KB）。")
                raw, _ = await self.tg.download_file(file_id)
                body = decode_uploaded_text(raw)
                if TXT_DOCUMENT_MAX_CHARS > 0 and len(body) > TXT_DOCUMENT_MAX_CHARS:
                    body = body[: TXT_DOCUMENT_MAX_CHARS - 12] + "\n…（內容已截斷）"
                return format_text_document_prompt(file_name or "upload.txt", body, text)
            if file_id:
                return await self._multipart_with_attachment(
                    text,
                    file_id,
                    file_name=file_name,
                    mime_type=mime_type,
                    file_size=file_size,
                )
        sticker = msg.get("sticker")
        if sticker and str(sticker.get("file_id") or ""):
            return await self._multipart_with_attachment(
                text,
                str(sticker["file_id"]),
                file_name="sticker.webp",
                mime_type="image/webp",
                file_size=int(sticker.get("file_size") or 0),
                default_text="請查看附加貼圖。",
            )
        video = msg.get("video") or msg.get("animation")
        if video and str(video.get("file_id") or ""):
            return await self._multipart_with_attachment(
                text,
                str(video["file_id"]),
                file_name=str(video.get("file_name") or ("video.mp4" if msg.get("video") else "animation.mp4")),
                mime_type=str(video.get("mime_type") or "video/mp4"),
                file_size=int(video.get("file_size") or 0),
                default_text="請查看附加影片。",
            )
        for key, default_name, default_mime, hint in (
            ("voice", "voice.ogg", "audio/ogg", "請查看附加語音。"),
            ("audio", "audio.mp3", "audio/mpeg", "請查看附加音訊。"),
        ):
            payload = msg.get(key)
            if payload and str(payload.get("file_id") or ""):
                file_name = str(payload.get("file_name") or default_name)
                return await self._multipart_with_attachment(
                    text,
                    str(payload["file_id"]),
                    file_name=file_name,
                    mime_type=str(payload.get("mime_type") or default_mime),
                    file_size=int(payload.get("file_size") or 0),
                    default_text=hint,
                )
        if not text:
            return None
        return text

    def _spawn_worker(
        self,
        job_id: str,
        tg_chat_id: int,
        status_id: int | None,
        user_key: str,
        thread_id: int = 0,
    ) -> None:
        fn = self.spawn_worker
        if fn is None:
            from deliver import spawn_worker

            fn = spawn_worker
        fn(job_id, int(tg_chat_id), int(status_id or 0), user_key, int(thread_id or 0))

    def recover_undelivered(self) -> int:
        from deliver import already_tg_delivered

        n = 0
        for user_key, job in self.state.iter_active_jobs():
            if is_ex_profile():
                from ex_dialogue import enabled as dialogue_enabled
                if dialogue_enabled() and self.state.chat(user_key).get("ex_dialogue"):
                    continue
            job_id = job.get("job_id")
            if not job_id or job_id == PENDING_JOB_ID:
                self.state.clear_active(user_key)
                continue
            if already_tg_delivered(job_id):
                self.state.clear_active(user_key, job_id)
                continue
            self._spawn_worker(
                job_id,
                int(job.get("tg_chat_id") or 0),
                job.get("status_id"),
                user_key,
                int(job.get("thread_id") or 0),
            )
            n += 1
        if n:
            log.info("re-attached %s undelivered telegram jobs", n)
        return n

    async def drain_idle_injects(self) -> None:
        for user_key, chat_id, item in self.state.idle_injects():
            content = item.get("content")
            if content is None or not chat_id:
                continue
            log.info("draining inject for %s", user_key)
            await self.run_prompt(
                user_key,
                chat_id,
                content,
                thread_id=int(item.get("thread_id") or 0),
            )

    async def drain_workspace_notices(self) -> None:
        try:
            data = await self.bridge.pop_notices()
        except Exception:
            return
        for notice in data.get("notices") or []:
            chat = int(notice.get("workbench_chat_id") or 0)
            text = str(notice.get("text") or "").strip()
            if not chat or not text:
                continue
            try:
                await self.send(chat, text, thread_id=int(notice.get("thread_id") or 0))
            except Exception:
                log.warning("workspace notice send failed", exc_info=True)

    async def run_prompt(
        self,
        user_key: str,
        chat_id: int,
        content: str | list[dict[str, Any]],
        *,
        ignore_busy: bool = False,
        claimed: bool = False,
        thread_id: int = 0,
    ) -> None:
        if ignore_busy:
            started = await self.bridge.start_job(
                self.state.chat(user_key)["bridge_chat_id"],
                [{"role": "user", "content": content}],
                self.model_for(user_key),
            )
            stop_msg = "嗯。" if (is_ex_profile() and immersive()) else (started.get("text") or "已送出 /stop。")
            await self.send(chat_id, stop_msg, thread_id=thread_id)
            if not started.get("killed"):
                self.state.clear_active(user_key)
            return
        if not claimed and not await self.claim_run(user_key, chat_id, content, thread_id=thread_id):
            return
        await self._dispatch_prompt(user_key, chat_id, content, thread_id=thread_id)

    async def _dispatch_prompt(
        self,
        user_key: str,
        chat_id: int,
        content: str | list[dict[str, Any]],
        thread_id: int = 0,
    ) -> None:
        status_id = None
        try:
            try:
                if is_ex_profile() and immersive():
                    try:
                        await self.tg.call("sendChatAction", chat_id=chat_id, action="typing")
                    except Exception:
                        log.debug("typing action failed", exc_info=True)
                    status_id = None
                else:
                    placeholder = await self.send(chat_id, STATUS_PLACEHOLDER, thread_id=thread_id)
                    status_id = placeholder["message_id"] if placeholder else None
            except Exception as exc:
                if not is_transient_telegram_error(exc):
                    raise
                log.warning("placeholder send failed: %s; dispatching without status", exc)
                await self._reset_http()
            try:
                started = await self.bridge.start_job(
                    self.state.chat(user_key)["bridge_chat_id"],
                    [{"role": "user", "content": content}],
                    self.model_for(user_key),
                )
            except Exception as exc:
                log.exception("bridge dispatch failed")
                self.state.clear_active(user_key)
                err = "……" if (is_ex_profile() and immersive()) else f"Claude Code 橋接失敗：{exc}"
                await self.send(chat_id, err, thread_id=thread_id)
                return
            if started.get("stopped"):
                self.state.clear_active(user_key)
                if status_id:
                    await self.edit_message(chat_id, status_id, started.get("text") or "已停止。")
                else:
                    await self.send(chat_id, started.get("text") or "已停止。", thread_id=thread_id)
                return
            job_id = started.get("job_id")
            if not job_id:
                self.state.clear_active(user_key)
                await self.send(chat_id, "派工失敗：沒有 job_id", thread_id=thread_id)
                return
            self.state.set_active(user_key, job_id, chat_id, status_id, thread_id)
            self._spawn_worker(job_id, chat_id, status_id, user_key, thread_id)
        finally:
            self.state.clear_active(user_key, PENDING_JOB_ID)

    async def _startup(self) -> None:
        delay = 3.0
        while True:
            try:
                await self.tg.call("deleteWebhook", drop_pending_updates=False)
                me = await self.tg.call("getMe")
                log.info("polling as @%s allowed=%s", me.get("username"), ",".join(sorted(self.allowed)))
                self.recover_undelivered()
                if is_ex_profile():
                    from ex_dialogue import enabled as dialogue_enabled, manager
                    if dialogue_enabled():
                        manager(self).restore()
                await self.drain_idle_injects()
                await self.drain_workspace_notices()
                return
            except Exception as exc:
                log.warning("telegram startup failed: %s; retry in %.0fs", exc, delay)
                await self._reset_http()
                await asyncio.sleep(delay)
                delay = min(delay * 2, 60.0)

    async def loop(self) -> None:
        await self._startup()
        delay = 3.0
        while True:
            try:
                updates = await asyncio.wait_for(
                    self.tg.get_updates(self.state.offset),
                    timeout=POLL_HTTP_READ + 10,
                )
                delay = 3.0
            except asyncio.TimeoutError:
                log.warning("getUpdates watchdog timeout; resetting HTTP client")
                await self._reset_http()
                continue
            except httpx.TimeoutException as exc:
                log.warning("getUpdates idle timeout: %s; resetting HTTP client", exc)
                await self._reset_http()
                continue
            except Exception as exc:
                if is_transient_telegram_error(exc):
                    log.warning("getUpdates failed: %s; retry in %.0fs", exc, delay)
                else:
                    log.exception("getUpdates failed")
                await self._reset_http()
                await asyncio.sleep(delay)
                delay = min(delay * 2, 30.0)
                continue
            for upd in updates:
                self.state.offset = int(upd["update_id"]) + 1
                asyncio.create_task(self._safe_handle(upd), name=f"tg-{upd.get('update_id')}")
            await self.drain_workspace_notices()

            if is_ex_profile():
                from ex_proactive import tick
                try:
                    await tick(self)
                except Exception:
                    log.exception("Ex proactive tick failed")

    async def _safe_handle(self, upd: dict[str, Any]) -> None:
        try:
            await self.handle_update(upd)
        except Exception:
            log.exception("update %s failed", upd.get("update_id"))
            user_key = update_user_key(upd)
            if user_key:
                self.state.clear_active(user_key, PENDING_JOB_ID)


async def strawtodo_queue_hint(http: httpx.AsyncClient | None = None) -> str:
    key = os.environ.get("STRAWTODO_API_KEY", "")
    if not key:
        return ""
    own = http is None
    client = http or make_http_client()
    try:
        todos = StrawToDoClient(
            os.environ.get("STRAWTODO_API_BASE", "http://127.0.0.1:3040"),
            key,
            client,
        )
        queue = await todos.queue()
        n = len(queue.get("todos") or [])
        if n:
            return f"佇列還有 {n} 張，/todo 可執行"
        return ""
    except Exception as exc:
        log.debug("strawtodo queue hint failed: %s", exc)
        return ""
    finally:
        if own:
            await client.aclose()


async def amain() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    bot = Bot()
    try:
        await bot.loop()
    finally:
        await bot.close()


def main() -> None:
    asyncio.run(amain())


if __name__ == "__main__":
    main()
