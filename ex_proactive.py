"""Low-frequency outreach for the isolated Ex profile (v1.0.1).

Runtime scheduling fields live in the existing locked Telegram state, never
in persona memories. No outreach until an authorized private message arrives.
"""
import logging
import os
import random
import time
from datetime import datetime
from zoneinfo import ZoneInfo

log = logging.getLogger(__name__)
VERSION = "1.0.1"
PAUSE = {"/proactive off", "不要主動傳訊息", "先不要主動找我", "暫停主動訊息"}
RESUME = {"/proactive on", "恢復主動訊息", "可以主動找我"}


def enabled():
    return os.environ.get("EX_PROACTIVE", "0") == "1"


def record_inbound(state, user, chat_id, text, *, now=None, delay=None):
    """Called only after the bot's private-chat and allow-list checks."""
    now = time.time() if now is None else now
    text = text.strip().rstrip("。！! ").lower()
    control = False if text in PAUSE else True if text in RESUME else None

    def update():
        rec = state._ensure_chat(user)
        outreach = rec.setdefault("ex_proactive", {})
        if control is not None:
            outreach["paused"] = not control
        outreach.update(last_inbound=now, chat_id=chat_id,
                        next_at=now + (random.uniform(4*3600, 8*3600) if delay is None else delay),
                        awaiting_reply=False)
    state._transact(update)
    return control


def due(rec, now):
    local = datetime.fromtimestamp(now, ZoneInfo("Asia/Taipei"))
    outreach = rec.get("ex_proactive", {})
    return bool(
        10 <= local.hour < 21
        and outreach.get("last_inbound")
        and outreach.get("chat_id")
        and not outreach.get("paused")
        and not outreach.get("awaiting_reply")
        and now >= outreach.get("next_at", float("inf"))
        and outreach.get("last_date") != local.date().isoformat()
        and not rec.get("active_job")
        and not rec.get("ex_dialogue", {}).get("dirty")
        and not rec.get("inject_queue")
        and not rec.get("attachment_buffer")
        and not rec.get("pending")
    )


async def tick(bot, *, now=None):
    if not enabled():
        return
    from ex_router import build_persona_prompt, resolve_active_slug
    from bot import PENDING_JOB_ID, is_allowed
    now = time.time() if now is None else now
    users = bot.state._transact(lambda: list(bot.state.data["chats"]), write=False)
    for user in users:
        if not is_allowed(user, bot.allowed):
            continue
        async with bot.user_lock(user):
            rec = bot.state.chat(user)
            if not due(rec, now):
                continue
            slug = resolve_active_slug(os.environ.get("TELEGRAM_BOT_ID", "ex"), user)
            if not slug:
                continue
            # All state reads, reservation and job claim are synchronous here;
            # an incoming message cannot race them within this event loop.
            prompt = build_persona_prompt(slug) + (
                "\n【此刻主動聯絡】這不是對方的新訊息。距離上次聊天已過幾小時。"
                "依你的性格與這段對話，選一個你想聊的小話題，主動傳一則自然短訊。"
                "可以分享此刻的想法、表達想聊，或接續之前對方提到的事。"
                "也可以依自己的好奇心提出一個問題，或先用已啟用的網路能力查查，再把有趣的發現、"
                "不同看法或還沒想通的地方拿來跟對方聊；不限 MBTI，也不必等待對方指派搜尋題目。"
                "題目由你選，不用每次查網路或硬找問題；沒有興趣就直接聊天。"
                "查過才說查過，引用查到的內容時自然附來源；上網操作與記憶寫入保持安靜。"
                "沒有合適的舊話題就簡單說想找對方聊聊；不要捏造新事件、行程或共同回憶。"
                "不責怪對方沒回，不要求立即回覆，不提排程或後台。只輸出訊息本身。\n"
            )
            chat_id = int(rec["ex_proactive"]["chat_id"])

            def reserve():
                p = bot.state._ensure_chat(user)["ex_proactive"]
                p.update(awaiting_reply=True,
                         last_date=datetime.fromtimestamp(now, ZoneInfo("Asia/Taipei")).date().isoformat())
            # Reserve before dispatch: an ambiguous timeout must not duplicate
            # outreach. A new inbound message rearms it, still at most daily.
            bot.state._transact(reserve)
            bot.state.set_active(user, PENDING_JOB_ID, chat_id, None, 0)
        try:
            await bot.run_prompt(user, chat_id, prompt, claimed=True)
        except Exception:
            bot.state.clear_active(user, PENDING_JOB_ID)
            log.exception("Ex proactive dispatch failed; no automatic retry")
