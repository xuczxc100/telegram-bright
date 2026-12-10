"""Independent Telegram delivery worker.

The Claude Code job already runs in its own systemd scope. This process follows
that job, talks to Telegram Bot API directly, and restarts telegram-bright if
the adapter is down. The adapter process is never required for execution.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable

log = logging.getLogger("cursor-tg-deliver")

TELEGRAM_UNIT = os.environ.get("TELEGRAM_UNIT", "telegram-bright.service")
STATE_FILE = Path(os.environ.get("STATE_FILE", "/var/lib/telegram-bright/state.json"))


def live_stream_enabled() -> bool:
    """Mid-job sentence streaming to Telegram (on by default; TG_LIVE_STREAM=0 to batch at end)."""
    return os.environ.get("TG_LIVE_STREAM", "1").strip().lower() not in ("0", "false", "no", "off")


BRIDGE_ROOT = Path(os.environ.get("BRIDGE_ROOT", "/opt/claude-code-telegram-bridge"))
JOBS_DIR = Path(os.environ.get("BRIDGE_STATE_DIR", "/var/lib/claude-code-telegram-bridge")) / "jobs"
DELIVER_DONE = "tg-delivered"


def inspect_telegram(run: Callable[..., subprocess.CompletedProcess] = subprocess.run) -> dict[str, Any]:
    proc = run(
        ["systemctl", "show", TELEGRAM_UNIT, "--property=ActiveState,SubState,MainPID,Result"],
        capture_output=True,
        text=True,
        timeout=8,
    )
    info: dict[str, Any] = {"ActiveState": "", "SubState": "", "MainPID": 0, "Result": "", "alive": False}
    for line in (proc.stdout or "").splitlines():
        if "=" not in line:
            continue
        k, _, v = line.partition("=")
        info[k] = int(v) if k == "MainPID" and v.isdigit() else v
    pid = int(info.get("MainPID") or 0)
    if pid:
        try:
            os.kill(pid, 0)
            info["alive"] = True
        except OSError:
            info["alive"] = False
    return info


def telegram_needs_repair(info: dict[str, Any]) -> bool:
    if info.get("ActiveState") != "active":
        return True
    if not info.get("alive"):
        return True
    return False


def repair_telegram(
    run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    sleep: Callable[[float], None] = time.sleep,
    inspect: Callable[[], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    # Ex isolated bot must never restart the main telegram-bright unit.
    if os.environ.get("TG_DELIVER_NO_REPAIR", "").strip().lower() in {"1", "true", "yes", "on"} or        os.environ.get("TG_PROFILE", "").strip().lower() in {"ex", "1", "true", "yes"}:
        return {
            "ok": True,
            "repaired": False,
            "before": "skipped",
            "note": "",
        }
    look = inspect or (lambda: inspect_telegram(run))
    before = look()
    if not telegram_needs_repair(before):
        return {
            "ok": True,
            "repaired": False,
            "before": before["ActiveState"],
            "note": "Telegram worker 正常",
        }
    run(["systemctl", "reset-failed", TELEGRAM_UNIT], capture_output=True, text=True, timeout=8)
    restarted = run(["systemctl", "restart", TELEGRAM_UNIT], capture_output=True, text=True, timeout=20)
    deadline = time.monotonic() + 15
    after = look()
    while time.monotonic() < deadline and telegram_needs_repair(after):
        sleep(0.5)
        after = look()
    ok = not telegram_needs_repair(after)
    if ok:
        note = (
            f"Telegram worker 當時已掛（{before.get('ActiveState') or 'unknown'}），"
            "已重啟 telegram-bright，現在輪詢正常"
        )
    else:
        err = (restarted.stderr or restarted.stdout or "").strip()[:200]
        note = f"Telegram worker 仍異常（{after.get('ActiveState') or 'unknown'}）{('：' + err) if err else ''}"
    return {
        "ok": ok,
        "repaired": True,
        "before": before.get("ActiveState"),
        "after": after.get("ActiveState"),
        "note": note,
    }


def attach_repair(result: str, repair: dict[str, Any] | None) -> str:
    text = (result or "").strip() or (
        "這一輪沒有產生可顯示的文字（可能被 /stop 中斷，或輸出全在工具卡裡）。"
        "請再送一次；若剛改並行調度，多個工作臺同時跑是預期行為。"
    )
    if not repair:
        return text
    return f"{text}\n\n——\n{repair.get('note') or 'Telegram worker 狀態未知'}"


def outward_job_text(job_id):
    import bot
    if not bot.is_ex_profile():
        return None
    from ex_dialogue import text_segments, visible_chat
    # Ex output is always private by default, including recovered legacy jobs.
    if not job_id or any(c not in "abcdef0123456789" for c in job_id):
        return ""
    root = JOBS_DIR / job_id
    return "\n".join(block for segment in text_segments(root) for block in visible_chat(segment))


def finalize_delivery_text(content: str, *, job_id: str = "") -> str:
    """Pick Telegram-visible body; re-read from disk if streaming render was empty."""
    import bot

    outward = outward_job_text(job_id)
    if outward is not None:
        return outward

    raw = (content or "").strip()
    body, _ = bot.prepare_telegram_delivery(raw)
    if body.strip():
        return body
    bridge = _bridge()
    job = bridge.Job(job_id) if job_id else None
    if job_id and job.finished():
        raw = bridge.render_finished_job(job)
        body, _ = bot.prepare_telegram_delivery(raw)
        if body.strip():
            return body
    if "Claude Code 異常結束" in raw or "Cursor 錯誤" in raw or "已停止" in raw:
        for line in raw.splitlines():
            if "Claude Code 異常結束" in line or "Cursor 錯誤" in line or line.strip() == "已停止。":
                return line.strip()
    return raw.strip()


def deliver_lock_path(job_id: str) -> Path:
    return JOBS_DIR / job_id / "tg-deliver.lock"


def mark_tg_delivered(job_id: str) -> None:
    path = JOBS_DIR / job_id / DELIVER_DONE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch()


def already_tg_delivered(job_id: str) -> bool:
    return (JOBS_DIR / job_id / DELIVER_DONE).exists()


def acquire_lock(job_id: str) -> int | None:
    path = deliver_lock_path(job_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(path), os.O_CREAT | os.O_RDWR, 0o644)
    try:
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return None
    os.ftruncate(fd, 0)
    os.write(fd, str(os.getpid()).encode())
    return fd


def spawn_worker(
    job_id: str,
    tg_chat_id: int,
    status_id: int,
    user_key: str,
    thread_id: int = 0,
    *,
    runner: Callable[..., Any] = subprocess.Popen,
) -> str:
    unit = f"cursor-tg-deliver-{job_id}.scope"
    python = sys.executable
    here = Path(__file__).resolve().parent
    script = str(Path(__file__).resolve())
    worker_cmd = [
        python,
        script,
        "--job-id",
        job_id,
        "--tg-chat",
        str(tg_chat_id),
        "--status-id",
        str(status_id or 0),
        "--user-key",
        user_key,
        "--thread-id",
        str(int(thread_id or 0)),
    ]
    # Scope units reject StandardOutput=*; keep the command in a cgroup only.
    state_dir = os.environ.get("BRIDGE_STATE_DIR", "/var/lib/claude-code-telegram-bridge")
    skip_systemd = os.environ.get("TG_DELIVER_NO_SYSTEMD", "").strip().lower() in {
        "1", "true", "yes", "on"
    } or os.environ.get("TG_PROFILE", "").strip().lower() in {"ex", "1", "true", "yes"}
    child_env = {
        **os.environ,
        "PYTHONPATH": f"{here}:{BRIDGE_ROOT}",
        "TG_LIVE_STREAM": os.environ.get("TG_LIVE_STREAM", "1"),
        "BRIDGE_STATE_DIR": state_dir,
    }
    if skip_systemd:
        runner(
            worker_cmd,
            cwd=str(here),
            start_new_session=True,
            stdin=subprocess.DEVNULL,
            env=child_env,
        )
    else:
        args = [
            "systemd-run",
            "--scope",
            "--quiet",
            "--collect",
            f"--unit={unit}",
            f"--working-directory={here}",
            f"--setenv=PYTHONPATH={here}:{BRIDGE_ROOT}",
            f"--setenv=TG_LIVE_STREAM={os.environ.get('TG_LIVE_STREAM', '1')}",
            f"--setenv=BRIDGE_STATE_DIR={state_dir}",
            "--",
            *worker_cmd,
        ]
        proc = runner(
            args,
            start_new_session=True,
            stdin=subprocess.DEVNULL,
        )
        poll = getattr(proc, "poll", None)
        if callable(poll):
            rc = poll()
            if rc is None:
                time.sleep(0.4)
                rc = poll()
            if rc not in (None, 0):
                log.warning("systemd-run deliver failed rc=%s; detaching python", rc)
                runner(
                    worker_cmd,
                    cwd=str(here),
                    start_new_session=True,
                    stdin=subprocess.DEVNULL,
                    env=child_env,
                )
    if not os.environ.get("CURSOR_TG_DELIVER_JOB"):
        log.info("spawned %s for job %s", unit, job_id)
    return unit


def _bridge():
    root = str(BRIDGE_ROOT)
    if root not in sys.path:
        sys.path.insert(0, root)
    import bridge

    return bridge


async def follow_job(job_id: str):
    bridge = _bridge()
    job = bridge.Job(job_id)
    renderer = bridge.Renderer()
    async for ev in bridge.tail_job(job):
        if ev is None:
            continue
        for kind, text in renderer.feed(ev):
            if kind == "content" and text:
                yield {"content": renderer.content}
    # Always rebuild from disk so exit/result races cannot drop assistant text.
    content = bridge.render_finished_job(job)
    if not (content or "").strip():
        note = bridge.job_failure_note(job, renderer)
        content = (renderer.content or "") + note
    yield {"done": True, "content": content, "result": renderer.result_text or ""}


class LivePublisher:
    """Send useful assistant text to Telegram as soon as a sentence is complete."""

    def __init__(self, tg: Any, *, chat_id: int, status_id: int, user_key: str, job_id: str, thread_id: int = 0):
        self.tg = tg
        self.chat_id = chat_id
        self.status_id = status_id
        self.user_key = user_key
        self.job_id = job_id
        self.thread_id = int(thread_id or 0)
        self.already = ""
        self.status_used = False
        self.last_id = status_id or 0
        self.sent_any = False
        self.strict_outward = outward_job_text(job_id) is not None

    async def push(self, content: str, *, final: bool = False, markup: dict | None = None) -> None:
        import bot

        if self.strict_outward:
            content = outward_job_text(self.job_id) or ""

        chunks, self.already = bot.live_useful_chunks(content, self.already, final=final)
        for i, chunk in enumerate(chunks):
            extra = markup if markup and i == len(chunks) - 1 else None
            await self._send(chunk, extra)

    async def _send(self, text: str, markup: dict | None) -> None:
        import bot

        if not (text or "").strip():
            return
        parts = bot.split_telegram(text)
        for j, part in enumerate(parts):
            extra = markup if markup and j == len(parts) - 1 else None
            mid = await self._post(part, extra)
            if mid:
                self.last_id = mid
                self.sent_any = True
                try:
                    bot.State(STATE_FILE).remember_message(
                        self.user_key,
                        message_id=mid,
                        role="assistant",
                        text=part,
                    )
                except Exception:
                    log.debug("remember live chunk failed", exc_info=True)

    async def _post(self, text: str, markup: dict | None) -> int:
        payload: dict[str, Any] = {"chat_id": self.chat_id, "text": text}
        if self.thread_id:
            payload["message_thread_id"] = self.thread_id
        if markup:
            payload["reply_markup"] = markup
        if self.status_id and not self.status_used:
            try:
                await self.tg.call(
                    "editMessageText",
                    chat_id=self.chat_id,
                    message_id=self.status_id,
                    text=text,
                    **({"reply_markup": markup} if markup else {}),
                )
                self.status_used = True
                return self.status_id
            except Exception as exc:
                if "message is not modified" in str(exc).lower():
                    self.status_used = True
                    return self.status_id
                log.warning("live edit failed: %s", exc)
        sent = await self.tg.call("sendMessage", **payload)
        return int((sent or {}).get("message_id") or 0)

    async def attach_keyboard(self, markup: dict | None) -> None:
        if not markup or not self.last_id:
            return
        try:
            await self.tg.call(
                "editMessageReplyMarkup",
                chat_id=self.chat_id,
                message_id=self.last_id,
                reply_markup=markup,
            )
        except Exception as exc:
            if "message is not modified" not in str(exc).lower():
                log.warning("keyboard attach failed: %s", exc)


async def finish_job_state(job_id: str, user_key: str, tg_chat_id: int, thread_id: int = 0) -> None:
    import bot

    mark_tg_delivered(job_id)
    try:
        _bridge().Job(job_id).mark_delivered()
    except Exception:
        log.debug("bridge delivered mark failed", exc_info=True)
    state = bot.State(STATE_FILE)
    state.clear_active(user_key, job_id)
    nxt = state.pop_inject(user_key)
    if nxt and nxt.get("content") is not None:
        await dispatch_followup(
            user_key,
            tg_chat_id,
            nxt["content"],
            thread_id=int(nxt.get("thread_id") or thread_id or 0),
        )
        return
    await wake_next_agent(job_id)


async def publish_and_finish(
    *,
    job_id: str,
    tg_chat_id: int,
    status_id: int,
    user_key: str,
    content: str,
    repair: dict[str, Any],
    already: str = "",
    last_id: int = 0,
    sent_any: bool = False,
    thread_id: int = 0,
) -> None:
    import bot

    tg = bot.TelegramApi(os.environ["TELEGRAM_BOT_TOKEN"], bot.make_http_client())
    try:
        pub = LivePublisher(
            tg,
            chat_id=tg_chat_id,
            status_id=status_id,
            user_key=user_key,
            job_id=job_id,
            thread_id=thread_id,
        )
        pub.already = already
        pub.status_used = bool(already) and bool(status_id)
        pub.last_id = last_id or status_id
        pub.sent_any = sent_any or bool(already)
        display = finalize_delivery_text(content, job_id=job_id)
        body, pick_options = bot.prepare_telegram_delivery(display)
        if not body.strip() and display.strip():
            body = display.strip()
        pick_markup = None
        if pick_options:
            pick_id = bot.save_reply_pick(user_key, pick_options)
            pick_markup = bot.reply_pick_keyboard(pick_id, pick_options)
        final_markup = bot.merge_inline_keyboards(pick_markup, bot.log_keyboard(job_id))
        if not body and pick_options:
            body = "請點下方快捷選項，或直接打字回覆。"
        await pub.push(body or display or content, final=True, markup=final_markup)
        if not pub.sent_any and not pub.strict_outward:
            await pub._send(
                attach_repair("", repair),
                bot.merge_inline_keyboards(pick_markup, bot.log_keyboard(job_id)),
            )
        elif repair and repair.get("repaired") and not pub.strict_outward:
            note = (repair.get("note") or "").strip()
            if note:
                await pub._send(f"——\n{note}", None)
        if not final_markup:
            await pub.attach_keyboard(bot.log_keyboard(job_id))
    finally:
        await tg.http.aclose()
    await finish_job_state(job_id, user_key, tg_chat_id, thread_id)


def _bridge_modules():
    root = str(BRIDGE_ROOT)
    if root not in sys.path:
        sys.path.insert(0, root)
    import agent_turns
    from workspaces import get_workspace, parse_workspace_chat_id
    return agent_turns, get_workspace, parse_workspace_chat_id


async def wake_next_agent(finished_job_id: str) -> None:
    try:
        agent_turns, get_workspace, parse_workspace_chat_id = _bridge_modules()
    except Exception:
        log.debug("turn scheduler import failed", exc_info=True)
        return
    try:
        agent_turns.release(finished_job_id)
        nxt = agent_turns.peek_next()
    except Exception:
        log.exception("turn release failed job=%s", finished_job_id)
        return
    if not nxt:
        return
    chat_id = str(nxt.get("chat_id") or "")
    ws_id = parse_workspace_chat_id(chat_id)
    rec = get_workspace(ws_id) if ws_id else None
    target_chat = int(nxt.get("tg_chat_id") or (rec or {}).get("workbench_chat_id") or 0)
    target_thread = int(nxt.get("thread_id") or (rec or {}).get("thread_id") or 0)
    target_user = str(nxt.get("user_key") or (f"ws:{ws_id}" if ws_id else ""))
    if not target_chat or not target_user:
        log.warning("cannot wake waiter job=%s chat=%s", nxt.get("job_id"), chat_id)
        return
    prompt = agent_turns.wake_prompt(str(nxt.get("prompt") or ""))
    try:
        await dispatch_followup(target_user, target_chat, prompt, thread_id=target_thread)
    except Exception:
        log.exception("wake dispatch failed chat=%s", chat_id)
        return
    try:
        agent_turns.take_waiter(chat_id=chat_id)
    except Exception:
        log.debug("take waiter failed chat=%s", chat_id, exc_info=True)


async def dispatch_followup(
    user_key: str,
    tg_chat_id: int,
    content: str | list[dict[str, Any]],
    thread_id: int = 0,
) -> None:
    import bot

    extra = {"message_thread_id": int(thread_id)} if thread_id else {}
    status_id = 0
    if not bot.is_ex_profile():
        tg = bot.TelegramApi(os.environ["TELEGRAM_BOT_TOKEN"], bot.make_http_client())
        try:
            sent = await tg.call("sendMessage", chat_id=tg_chat_id, text="接著處理上一則…", **extra)
            status_id = sent.get("message_id") if sent else 0
        finally:
            await tg.http.aclose()
    client = bot.BridgeClient(
        os.environ.get("BRIDGE_URL", "http://127.0.0.1:8646"),
        os.environ["BRIDGE_API_KEY"],
        os.environ.get("BRIDGE_EMAIL", ""),
        os.environ.get("BRIDGE_ROLE", "admin"),
        bot.make_http_client(),
    )
    try:
        started = await client.start_job(
            bot.State(STATE_FILE).chat(user_key)["bridge_chat_id"],
            [{"role": "user", "content": content}],
            os.environ.get("BRIDGE_MODEL", "auto"),
        )
    finally:
        await client.http.aclose()
    if started.get("stopped"):
        return
    job_id = started.get("job_id")
    if not job_id:
        return
    bot.State(STATE_FILE).set_active(user_key, job_id, tg_chat_id, status_id, thread_id)
    spawn_worker(job_id, tg_chat_id, int(status_id or 0), user_key, thread_id)


async def run_worker(job_id: str, tg_chat_id: int, status_id: int, user_key: str, thread_id: int = 0) -> None:
    import bot

    if already_tg_delivered(job_id):
        log.info("job %s already delivered", job_id)
        state = bot.State(STATE_FILE)
        state.clear_active(user_key, job_id)
        nxt = state.pop_inject(user_key)
        if nxt and nxt.get("content") is not None:
            await dispatch_followup(
                user_key,
                tg_chat_id,
                nxt["content"],
                thread_id=int(nxt.get("thread_id") or thread_id or 0),
            )
        return
    lock = acquire_lock(job_id)
    if lock is None:
        log.info("job %s deliver already running", job_id)
        return
    try:
        start_repair = repair_telegram()
        content = ""
        follow_error = ""
        tg = bot.TelegramApi(os.environ["TELEGRAM_BOT_TOKEN"], bot.make_http_client())
        pub = LivePublisher(
            tg,
            chat_id=tg_chat_id,
            status_id=status_id,
            user_key=user_key,
            job_id=job_id,
            thread_id=thread_id,
        )
        try:
            try:
                async for ev in follow_job(job_id):
                    if live_stream_enabled() and ev.get("content") is not None:
                        await pub.push(ev["content"])
                    if ev.get("done"):
                        content = ev.get("content") or ev.get("result") or ""
            except Exception as exc:
                log.exception("follow_job failed")
                follow_error = f"回傳過程失敗：{exc}"
        finally:
            await tg.http.aclose()
        end_repair = repair_telegram()
        repair = start_repair if start_repair.get("repaired") else end_repair
        await publish_and_finish(
            job_id=job_id,
            tg_chat_id=tg_chat_id,
            status_id=status_id,
            user_key=user_key,
            content=content or follow_error or "",
            repair=repair,
            already=pub.already,
            last_id=pub.last_id,
            sent_any=pub.sent_any,
            thread_id=thread_id,
        )
        log.info("job %s delivered repaired=%s", job_id, repair.get("repaired"))
    except Exception:
        log.exception("deliver worker failed for job %s", job_id)
        raise
    finally:
        os.close(lock)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Claude Code Telegram delivery worker")
    p.add_argument("--job-id", required=True)
    p.add_argument("--tg-chat", type=int, required=True)
    p.add_argument("--status-id", type=int, default=0)
    p.add_argument("--user-key", required=True)
    p.add_argument("--thread-id", type=int, default=0)
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    args = parse_args(argv)
    handlers: list[logging.Handler] = [logging.StreamHandler()]
    log_path = JOBS_DIR / args.job_id / "tg-deliver.log"
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        handlers.append(logging.FileHandler(log_path, encoding="utf-8"))
    except OSError:
        pass
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=handlers,
        force=True,
    )
    os.environ["CURSOR_TG_DELIVER_JOB"] = args.job_id
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    asyncio.run(run_worker(args.job_id, args.tg_chat, args.status_id, args.user_key, args.thread_id))


if __name__ == "__main__":
    main()
