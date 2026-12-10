import asyncio
import json
import os
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

import httpx

from topic_title import (
    is_copy_title,
    is_placeholder_topic_name,
    sanitize_generated_topic_title,
    should_auto_title_workspace,
    topic_stamp,
    with_topic_stamp,
)
from bot import (
    Bot,
    CALLBACK_DROP,
    CALLBACK_RUN,
    HELP,
    PENDING_JOB_ID,
    REPLY_BODY_MARK,
    REPLY_CONTEXT_MARK,
    STATUS_PLACEHOLDER,
    State,
    TelegramApi,
    content_preview,
    content_to_parts,
    decode_uploaded_text,
    document_is_text_upload,
    document_is_image_upload,
    sanitize_upload_filename,
    BINARY_ATTACHMENT_MAX_BYTES,
    TXT_DOCUMENT_MAX_BYTES,
    extract_command,
    format_external_reply,
    format_reply_block,
    format_text_document_prompt,
    format_todo_queue,
    origin_author,
    is_allowed,
    is_attachment_only_submission,
    is_idle_poll_error,
    is_transient_telegram_error,
    job_log_sig,
    log_keyboard,
    make_http_client,
    merge_buffered_attachment_contents,
    merge_reply_content,
    message_kind,
    quote_text_of,
    summarize_update,
    parse_callback,
    reply_author,
    retry_transient,
    split_telegram,
    live_useful_chunks,
    strip_actions,
    prepare_telegram_delivery,
    parse_pick_callback,
    reply_pick_keyboard,
    save_reply_pick,
    load_reply_pick,
    merge_inline_keyboards,
    todo_list_keyboard,
    topic_thread_id,
    update_user_key,
    workspace_lane,
    forwarded_chat,
    parse_chat_id_text,
    forum_topic_url,
)


class HttpClientTests(unittest.TestCase):
    def test_binds_ipv4(self):
        client = make_http_client()
        try:
            pool = client._transport._pool
            self.assertEqual(pool._local_address, "0.0.0.0")
            self.assertEqual(getattr(pool, "_retries", 2), 2)
            self.assertEqual(client.timeout.connect, 15.0)
            self.assertEqual(client.timeout.read, 60.0)
        finally:
            asyncio.run(client.aclose())

    def test_idle_poll_errors(self):
        self.assertTrue(is_idle_poll_error(httpx.ReadTimeout("read")))
        self.assertTrue(is_idle_poll_error(asyncio.TimeoutError()))
        self.assertFalse(is_idle_poll_error(RuntimeError("no")))

    def test_transient_network_errors(self):
        self.assertTrue(is_transient_telegram_error(httpx.ConnectError("dns")))
        self.assertTrue(is_transient_telegram_error(OSError(-2, "Name or service not known")))
        self.assertFalse(is_transient_telegram_error(RuntimeError("telegram 400")))

    def test_retry_transient_succeeds_after_connect_error(self):
        hits = {"n": 0}

        async def op():
            hits["n"] += 1
            if hits["n"] == 1:
                raise httpx.ConnectError("tls")
            return "ok"

        resets = {"n": 0}

        async def reset():
            resets["n"] += 1

        with patch("bot.TG_RETRY_BACKOFF", 0):
            self.assertEqual(asyncio.run(retry_transient(op, reset=reset, label="send")), "ok")
        self.assertEqual(hits["n"], 2)
        self.assertEqual(resets["n"], 1)

    def test_update_user_key(self):
        self.assertEqual(update_user_key(private_message(8857248716, "hi")), "8857248716")
        self.assertEqual(update_user_key(callback_update(42, "i:abc")), "42")
        self.assertIsNone(update_user_key({"update_id": 1}))

    def test_telegram_api_retries_connect_error(self):
        class FakeHttp:
            def __init__(self):
                self.n = 0

            async def post(self, url, json=None, timeout=None):
                self.n += 1
                if self.n == 1:
                    raise httpx.ConnectError("start_tls")

                class Resp:
                    status_code = 200

                    def raise_for_status(self):
                        return None

                    def json(self):
                        return {"ok": True, "result": {"message_id": 7}}

                return Resp()

            async def aclose(self):
                return None

        api = TelegramApi("token", FakeHttp())
        resets = {"n": 0}

        async def reset():
            resets["n"] += 1

        api._reset_http = reset
        with patch("bot.TG_RETRY_BACKOFF", 0):
            result = asyncio.run(api.call("sendMessage", chat_id=1, text="hi"))
        self.assertEqual(result, {"message_id": 7})
        self.assertEqual(api.http.n, 2)
        self.assertEqual(resets["n"], 1)


class AllowedTests(unittest.TestCase):
    def test_allow_listed_id(self):
        self.assertTrue(is_allowed(8857248716, {"8857248716"}))
        self.assertTrue(is_allowed("8857248716", {"8857248716"}))

    def test_reject_others(self):
        self.assertFalse(is_allowed(1, {"8857248716"}))
        self.assertFalse(is_allowed(None, {"8857248716"}))
        self.assertFalse(is_allowed(8857248716, set()))


class SplitTests(unittest.TestCase):
    def test_short(self):
        self.assertEqual(split_telegram("hi", 10), ["hi"])

    def test_empty(self):
        self.assertEqual(split_telegram(""), ["（沒有文字）"])

    def test_paragraph_split(self):
        text = ("a" * 8) + "\n\n" + ("b" * 8)
        self.assertEqual(split_telegram(text, 10), ["aaaaaaaa", "bbbbbbbb"])

    def test_hard_cut(self):
        parts = split_telegram("x" * 25, 10)
        self.assertEqual("".join(parts), "x" * 25)
        self.assertTrue(all(len(p) <= 10 for p in parts))


class CommandTests(unittest.TestCase):
    def test_plain(self):
        self.assertEqual(extract_command("修這個 bug"), (None, "修這個 bug"))

    def test_stop_mention(self):
        self.assertEqual(extract_command("/stop@wastebasebot"), ("/stop", ""))

    def test_new_with_rest(self):
        self.assertEqual(extract_command("/new 之後再說"), ("/new", "之後再說"))

    def test_todo_command_is_not_advertised(self):
        self.assertEqual(extract_command("/todo"), ("/todo", ""))
        self.assertNotIn("/todo", HELP)
        self.assertNotIn("StrawToDo", HELP)
        self.assertNotIn("放入會議提示", HELP)
        self.assertNotIn("Hermes", HELP)
        self.assertIn("查看 log", HELP)
        self.assertIn("回覆某一則訊息", HELP)
        self.assertIn("共用記憶", HELP)
        self.assertIn("/new 只開新對話，不刪共用記憶", HELP)
        self.assertIn("Telegram 每輪直接啟動 Claude Code CLI", HELP)
        self.assertIn("每個對話／工作臺各自保存 Claude Code session", HELP)
        self.assertIn("滿了可取代閒置超過 5 分鐘的場", HELP)
        self.assertIn("/usage", HELP)
        self.assertIn("/model", HELP)
        self.assertIn("方案用量", HELP)


class StripActionsTests(unittest.TestCase):
    def test_keeps_plain_result(self):
        self.assertEqual(strip_actions("修好了。"), "修好了。")

    def test_drops_tool_codespace(self):
        text = (
            '<details type="tool_calls" done="true" id="call-1" name="讀取 SKILL.md" arguments="{}">\n'
            "<summary>Tool Executed</summary>\n\n"
            "```markdown\nsecret tool output\n```\n"
            "</details>\n\n"
            "這是最終結果。"
        )
        out = strip_actions(text)
        self.assertEqual(out, "這是最終結果。")
        self.assertNotIn("tool_calls", out)
        self.assertNotIn("secret tool output", out)
        self.assertNotIn("<details", out)

    def test_streaming_incomplete_details_hidden(self):
        text = '前面\n<details type="tool_calls" done="true" id="x"'
        self.assertEqual(strip_actions(text), "前面")

    def test_unwraps_preface_and_keeps_previous_result(self):
        text = (
            "<details>\n<summary>上一輪在背景完成的回覆（當時網頁未收到）</summary>\n\n"
            '<details type="tool_calls" done="true" id="old" name="讀取 a" arguments="{}">\n'
            "<summary>Tool Executed</summary>\n\n```text\nACTION\n```\n</details>\n\n"
            "上一輪結果。\n\n</details>\n\n"
            "這一輪結果。"
        )
        out = strip_actions(text)
        self.assertIn("上一輪結果。", out)
        self.assertIn("這一輪結果。", out)
        self.assertNotIn("ACTION", out)
        self.assertNotIn("上一輪在背景完成", out)

    def test_old_blockquote_tools(self):
        text = "> 讀取 `/opt/telegram-bright/bot.py`\n\n> 尋找檔案 `**/*`\n\n完成。"
        self.assertEqual(strip_actions(text), "完成。")

    def test_tools_only_is_empty(self):
        text = (
            '<details type="tool_calls" done="true" id="a" name="讀取 x" arguments="{}">\n'
            "<summary>Tool Executed</summary>\n\n```text\nx\n```\n</details>\n\n"
        )
        self.assertEqual(strip_actions(text), "")

    def test_tg_reply_becomes_buttons_not_body(self):
        text = (
            "請選一個方向。\n\n"
            '<details type="tg_reply">\n<summary>快捷選項</summary>\n\n'
            "- 繼續直接做\n"
            "- 先出 HTML 報告\n"
            "button: 暫停\n"
            "</details>"
        )
        body, opts = prepare_telegram_delivery(text)
        self.assertEqual(body, "請選一個方向。")
        self.assertEqual(opts, ["繼續直接做", "先出 HTML 報告", "暫停"])
        self.assertNotIn("tg_reply", strip_actions(text))
        pick_id = save_reply_pick("42", opts)
        kb = reply_pick_keyboard(pick_id, opts)
        self.assertEqual(len(kb["inline_keyboard"]), 2)
        cb = kb["inline_keyboard"][0][0]["callback_data"]
        self.assertEqual(parse_pick_callback(cb), (pick_id, 0))
        self.assertEqual(load_reply_pick(pick_id, 0), "繼續直接做")
        merged = merge_inline_keyboards(kb, log_keyboard("a" * 32))
        self.assertEqual(len(merged["inline_keyboard"]), 3)

    def test_collapses_duplicated_assistant_paragraph(self):
        msg = "先看 Telegram bot 現在怎麼把動作跟結果送出去。"
        self.assertEqual(strip_actions(msg + msg), msg)

    def test_live_chunks_flush_sentences_and_hold_partial(self):
        first, already = live_useful_chunks("先看 bot", "")
        self.assertEqual(first, [])
        self.assertEqual(already, "")
        chunks, already = live_useful_chunks("先看 bot。接著改 deliver", already)
        self.assertEqual(chunks, ["先看 bot。"])
        chunks, already = live_useful_chunks(
            "先看 bot。接著改 deliver。\n\n最後一段。",
            already,
        )
        self.assertEqual(chunks, ["接著改 deliver。", "最後一段。"])
        more, already = live_useful_chunks(
            "先看 bot。接著改 deliver。\n\n最後一段。還有半句",
            already,
        )
        self.assertEqual(more, [])
        leftover, already = live_useful_chunks(
            "先看 bot。接著改 deliver。\n\n最後一段。還有半句沒句號",
            already,
            final=True,
        )
        self.assertEqual(leftover, ["還有半句沒句號"])

    def test_live_chunks_skip_tool_cards(self):
        text = (
            "開始修。\n"
            '<details type="tool_calls" done="true" id="a" name="讀取 x" arguments="{}">\n'
            "<summary>Tool Executed</summary>\n\n```text\nx\n```\n</details>\n\n"
            "工具卡不要出。"
        )
        chunks, already = live_useful_chunks(text, "")
        self.assertEqual(chunks, ["開始修。", "工具卡不要出。"])
        self.assertNotIn("tool_calls", " ".join(chunks))


class TextDocumentTests(unittest.TestCase):
    def test_document_is_text_upload(self):
        self.assertTrue(document_is_text_upload({"file_name": "notes.txt"}))
        self.assertTrue(document_is_text_upload({"mime_type": "text/plain"}))
        self.assertFalse(document_is_text_upload({"file_name": "photo.jpg", "mime_type": "image/jpeg"}))

    def test_document_is_image_upload(self):
        self.assertTrue(document_is_image_upload({"mime_type": "image/jpeg"}))
        self.assertTrue(document_is_image_upload({"file_name": "scan.PNG"}))
        self.assertFalse(document_is_image_upload({"file_name": "report.pdf"}))

    def test_sanitize_upload_filename(self):
        self.assertEqual(sanitize_upload_filename("報告 v1.pdf"), "報告_v1.pdf")
        self.assertTrue(sanitize_upload_filename("", "pdf").endswith(".pdf"))
        self.assertGreaterEqual(BINARY_ATTACHMENT_MAX_BYTES, 0)
        self.assertGreaterEqual(TXT_DOCUMENT_MAX_BYTES, 0)

    def test_decode_uploaded_text_utf8_bom(self):
        self.assertEqual(decode_uploaded_text(b"\xef\xbb\xbfhi"), "hi")

    def test_format_text_document_prompt(self):
        out = format_text_document_prompt("a.txt", "line1", "請摘要")
        self.assertIn("a.txt", out)
        self.assertIn("line1", out)
        self.assertIn("請摘要", out)


class ReplyContextTests(unittest.TestCase):
    def test_author_and_kind(self):
        self.assertEqual(reply_author({"from": {"is_bot": True, "first_name": "Cursor"}}), "助理")
        self.assertEqual(reply_author({"from": {"is_bot": False, "first_name": "CZ"}}), "你（CZ）")
        self.assertEqual(message_kind({"text": "hi"}), "文字")
        self.assertEqual(message_kind({"photo": [{"file_id": "p"}], "caption": "圖"}), "圖片")
        self.assertEqual(message_kind({"sticker": {"emoji": "👍"}}), "貼圖")

    def test_format_reply_block_assistant_text(self):
        block = format_reply_block(
            {
                "message_id": 77,
                "from": {"is_bot": True, "first_name": "Cursor"},
                "text": "先前建議重啟服務。",
            }
        )
        self.assertIn(REPLY_CONTEXT_MARK, block)
        self.assertIn("來源：助理", block)
        self.assertIn("類型：文字", block)
        self.assertIn("Telegram message_id：77", block)
        self.assertIn("先前建議重啟服務。", block)
        self.assertIn(REPLY_BODY_MARK, block)
        self.assertNotIn("引用片段", block)

    def test_format_reply_block_quote_and_photo(self):
        block = format_reply_block(
            {
                "message_id": 8,
                "from": {"id": 42, "is_bot": False, "first_name": "CZ"},
                "photo": [{"file_id": "p"}],
                "caption": "這張截圖有錯",
            },
            {"text": "截圖有錯", "position": 2},
        )
        self.assertIn("來源：你（CZ）", block)
        self.assertIn("類型：圖片", block)
        self.assertIn("引用片段：", block)
        self.assertIn("截圖有錯", block)
        self.assertIn("完整原文：", block)
        self.assertIn("這張截圖有錯", block)

    def test_format_empty_media(self):
        block = format_reply_block({"from": {"is_bot": True}, "sticker": {"emoji": "👍"}})
        self.assertIn("（貼圖，沒有文字）", block)

    def test_merge_plain_string(self):
        out = merge_reply_content("修這個", "BLOCK")
        self.assertEqual(out, "BLOCK\n\n修這個")

    def test_merge_with_reply_image(self):
        image = {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,xx"}}
        out = merge_reply_content("看這張", "BLOCK", image)
        self.assertEqual(out[0]["text"], "BLOCK")
        self.assertEqual(out[1], image)
        self.assertEqual(out[2]["text"], "看這張")

    def test_no_reply_returns_empty_block(self):
        self.assertEqual(format_reply_block(None), "")

    def test_fallback_fills_empty_reply(self):
        block = format_reply_block(
            {"message_id": 9, "from": {"is_bot": True}, "photo": [{"file_id": "p"}]},
            fallback_text="先前建議重啟服務。",
        )
        self.assertIn("先前建議重啟服務。", block)
        self.assertIn("來源：助理", block)

    def test_external_reply_uses_origin_and_fallback(self):
        block = format_external_reply(
            {
                "origin": {"type": "user", "sender_user": {"is_bot": True, "first_name": "Cursor"}},
                "message_id": 12,
                "photo": [{"file_id": "p"}],
            },
            {"text": "截圖有錯"},
            "這張截圖有錯",
        )
        self.assertIn(REPLY_CONTEXT_MARK, block)
        self.assertIn("來源：助理", block)
        self.assertIn("引用片段：", block)
        self.assertIn("這張截圖有錯", block)
        self.assertEqual(origin_author({"type": "hidden_user", "sender_user_name": "隱"}), "隱")
        self.assertEqual(quote_text_of({"text": " hi "}), "hi")

    def test_summarize_update_flags(self):
        summary = summarize_update(
            {
                "update_id": 3,
                "message": {
                    "message_id": 4,
                    "text": "那新增那個功能啊",
                    "reply_to_message": {"message_id": 2, "text": "如果看不到就新增功能"},
                    "quote": {"text": "新增功能"},
                },
            }
        )
        self.assertTrue(summary["has_reply_to"])
        self.assertTrue(summary["has_quote"])
        self.assertEqual(summary["reply_to_id"], 2)
        self.assertIn("如果看不到就新增功能", summary["reply_preview"])


class PreviewAndCallbackTests(unittest.TestCase):
    def test_preview_truncates(self):
        self.assertEqual(content_preview("短訊"), "短訊")
        self.assertTrue(content_preview("x" * 50, 10).endswith("…"))
        self.assertEqual(len(content_preview("x" * 50, 10)), 10)

    def test_preview_image_parts(self):
        self.assertEqual(
            content_preview([{"type": "text", "text": "看圖"}, {"type": "image_url", "image_url": {"url": "x"}}]),
            "看圖",
        )

    def test_parse_callback_rejects_todo_actions(self):
        self.assertIsNone(parse_callback("r:STD-12"))
        self.assertIsNone(parse_callback("x:STD-12"))
        self.assertIsNone(parse_callback("i:abc"))
        self.assertIsNone(parse_callback("d:abc"))
        self.assertIsNone(parse_callback("nope"))
        self.assertIsNone(parse_callback("z:abc"))

    def test_todo_keyboard_is_not_used_by_claude_code_bot(self):
        self.assertIsNone(parse_callback("r:STD-12"))
        self.assertIsNone(parse_callback("x:STD-12"))

    def test_keyboards(self):
        items = [{"identifier": "STD-12", "title": "修 bug"}]
        self.assertIn("STD-12", format_todo_queue({"todos": items, "in_progress": [], "in_review": []}))
        todo_kb = todo_list_keyboard(items)
        self.assertEqual(todo_kb["inline_keyboard"][0][0]["callback_data"], "r:STD-12")
        self.assertEqual(todo_kb["inline_keyboard"][0][1]["callback_data"], "x:STD-12")
        self.assertTrue(all(len(btn["callback_data"]) < 64 for row in todo_kb["inline_keyboard"] for btn in row))


class AttachmentBufferTests(unittest.TestCase):
    def test_attachment_only_without_caption(self):
        photo_msg = {"photo": [{"file_id": "p1"}], "document": None}
        self.assertTrue(is_attachment_only_submission("", photo_msg))
        self.assertFalse(is_attachment_only_submission("修一下", photo_msg))
        txt_doc = {
            "document": {
                "file_id": "d1",
                "file_name": "note.txt",
                "mime_type": "text/plain",
            }
        }
        self.assertFalse(is_attachment_only_submission("", txt_doc))

    def test_merge_buffered_contents(self):
        first = [
            {"type": "text", "text": "請查看附加圖片。"},
            {"type": "image_url", "image_url": {"url": "a"}},
        ]
        second = {"type": "text", "text": "請改成 A"}
        merged = merge_buffered_attachment_contents([{"content": first}], second)
        self.assertIsInstance(merged, list)
        self.assertEqual(len(merged), 3)
        self.assertEqual(merged[-1]["text"], "請改成 A")
        self.assertEqual(content_to_parts("plain"), [{"type": "text", "text": "plain"}])


class QueueStateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "state.json"
        self.state = State(self.path)

    def tearDown(self):
        self.tmp.cleanup()

    def test_bridge_model_override_persists(self):
        user = "42"
        self.state.set_bridge_model(user, "claude-sonnet-4.5")
        other = State(self.path)
        self.assertEqual(other.chat(user).get("bridge_model"), "claude-sonnet-4.5")
        other.set_bridge_model(user, None)
        self.assertFalse(other.chat(user).get("bridge_model"))

    def test_inject_fifo_clears_on_new_chat(self):
        user = "42"
        self.state.add_item(user, "inject_queue", {"id": "1", "content": "a"})
        self.state.add_item(user, "inject_queue", {"id": "2", "content": "b"})
        first = self.state.pop_inject(user)
        self.assertEqual(first["content"], "a")
        old_chat = self.state.chat(user)["bridge_chat_id"]
        new_chat = self.state.reset_chat(user)
        self.assertNotEqual(old_chat, new_chat)
        self.assertEqual(self.state.chat(user)["inject_queue"], [])

    def test_active_job_persists_and_clears(self):
        self.state.set_active("42", "ab" * 16, 42, 9)
        other = State(self.path)
        self.assertTrue(other.is_busy("42"))
        self.assertEqual(other.iter_active_jobs()[0][1]["job_id"], "ab" * 16)
        other.clear_active("42", "nope")
        self.assertTrue(other.is_busy("42"))
        other.clear_active("42", "ab" * 16)
        self.assertFalse(other.is_busy("42"))
        self.assertEqual(other.iter_active_jobs(), [])

    def test_offset_update_does_not_restore_cleared_job(self):
        self.state.set_active("42", "ab" * 16, 42, 9)
        other = State(self.path)
        other.clear_active("42", "ab" * 16)
        other.add_item("42", "inject_queue", {"id": "i1", "content": "全部安排修復"})
        self.state.offset = 99
        disk = State(self.path)
        self.assertFalse(disk.is_busy("42"))
        self.assertEqual(disk.offset, 99)
        self.assertEqual(disk.chat("42")["inject_queue"][0]["content"], "全部安排修復")
        drained = disk.idle_injects()
        self.assertEqual(drained[0][2]["content"], "全部安排修復")
        self.assertEqual(State(self.path).chat("42")["inject_queue"], [])

    def test_attachment_buffer_scoped_by_thread(self):
        user = "42"
        self.state.append_attachment_buffer(
            user,
            content=[{"type": "text", "text": "img"}],
            tg_chat_id=100,
            thread_id=0,
        )
        self.state.append_attachment_buffer(
            user,
            content="other",
            tg_chat_id=100,
            thread_id=5,
        )
        self.assertEqual(self.state.attachment_buffer_count(user, 100, 0), 1)
        taken = self.state.take_attachment_buffer(user, 100, 0)
        self.assertEqual(len(taken), 1)
        self.assertEqual(self.state.attachment_buffer_count(user, 100, 5), 1)
        self.assertEqual(self.state.attachment_buffer_count(user, 100, 0), 0)

    def test_stale_pending_is_released(self):
        self.state.set_active("42", PENDING_JOB_ID, 42, None)
        self.assertTrue(self.state.is_busy("42"))
        self.assertTrue(self.state.release_stale_pending("42", max_age=0))
        self.assertFalse(self.state.is_busy("42"))
        self.state.set_active("42", PENDING_JOB_ID, 42, None)
        self.assertFalse(self.state.release_stale_pending("42", max_age=600))
        self.assertTrue(self.state.is_busy("42"))
        self.state.set_active("42", "ab" * 16, 42, 9)
        self.assertFalse(self.state.release_stale_pending("42", max_age=0))
        self.assertTrue(self.state.is_busy("42"))

    def test_recent_message_ledger(self):
        self.state.set_active("42", "ab" * 16, 42, 9)
        self.state.remember_message("42", message_id=10, role="assistant", text="如果看不到就新增功能")
        self.state.remember_message("42", message_id=11, role="user", text="那新增那個功能啊")
        hit = self.state.lookup_recent("42", 10)
        self.assertEqual(hit["text"], "如果看不到就新增功能")
        self.assertEqual(self.state.user_for_chat(42), "42")
        self.state.write_last_update({"has_reply_to": True, "text": "x"})
        saved = json.loads((self.path.parent / "last-update.json").read_text(encoding="utf-8"))
        self.assertTrue(saved["has_reply_to"])


class RecordingApi:
    def __init__(self):
        self.calls: list[tuple[str, dict]] = []
        self.n = 0

    async def call(self, method: str, **params):
        self.n += 1
        self.calls.append((method, params))
        if method == "sendMessage":
            return {"message_id": self.n}
        if method == "createForumTopic":
            return {"message_thread_id": 77, "name": params.get("name")}
        return True

    def methods(self) -> list[str]:
        return [m for m, _ in self.calls]

    def last(self, method: str) -> dict:
        for name, params in reversed(self.calls):
            if name == method:
                return params
        raise AssertionError(f"no {method}")


class StreamFieldTests(unittest.TestCase):
    def test_log_keyboard_url(self):
        os.environ["BRIDGE_API_KEY"] = "k"
        os.environ["JOB_LOG_PUBLIC_BASE"] = "https://hermes.wastebase.xyz/cursor-jobs"
        job = "b" * 32
        kb = log_keyboard(job)
        url = kb["inline_keyboard"][0][0]["url"]
        self.assertTrue(url.startswith("https://hermes.wastebase.xyz/cursor-jobs/" + job + "/log?sig="))
        self.assertIn(job_log_sig(job, "k"), url)
        self.assertEqual(kb["inline_keyboard"][0][0]["text"], "查看 log")
        self.assertIsNone(log_keyboard("nope"))


class FakeBridge:
    def __init__(self):
        self.prompts: list = []
        self.chat_ids: list = []
        self.started = asyncio.Event()
        self.job_id = "c" * 32
        self.n = 0
        self.rotated = False
        self.rotated_chat = None
        self.workspaces: list = []
        self.notices: list = []
        self.title_prompts: list = []
        self.next_replaced: dict | None = None
        self.usage_payload: dict = {
            "ok": True,
            "text": "Cursor 用量 · Pro（$20/mo）\n週期到 11/4\n含額   ████████░░░░  58%",
        }

    async def usage(self):
        return dict(self.usage_payload)

    async def health(self):
        return {
            "ok": True,
            "running_jobs": [],
            "resident": {"ok": True, "session_id": "ses-test", "turns": 2, "uptime": 9, "enabled": True},
            "turns": {"mode": "parallel", "active": 2, "queued": 0, "running": []},
        }

    async def rotate(self, chat_id=None):
        self.rotated = True
        self.rotated_chat = chat_id
        return {"ok": True, "rotated": True, "session_id": "ses-new"}

    async def list_workspaces(self):
        return {"workspaces": list(self.workspaces)}

    async def create_workspace(self, name):
        given = (name or "").strip()
        rec = {
            "id": f"ws{len(self.workspaces) + 1:04d}abcd"[:12],
            "name": with_topic_stamp(given) if given else f"工作臺 {topic_stamp()}",
            "auto_title": not bool(given),
            "thread_id": 0,
            "workbench_chat_id": 0,
            "running": True,
            "busy": False,
            "idle_left": 3600,
            "chat_id": "",
        }
        rec["chat_id"] = f"tg-ws-{rec['id']}"
        if self.next_replaced:
            rec["replaced"] = self.next_replaced
            self.next_replaced = None
        self.workspaces.append(rec)
        return rec

    async def generate_topic_title(self, text, kind="文字"):
        self.title_prompts.append(text)
        if not (text or "").strip():
            return kind if kind not in {"文字", "訊息"} else ""
        return "修銀行同步"

    async def rename_workspace(self, ws_id, name):
        for row in self.workspaces:
            if row["id"] == ws_id:
                row["name"] = name
                row["auto_title"] = False
                return row
        raise RuntimeError("not found")

    async def bind_workspace(self, ws_id, thread_id, workbench_chat_id):
        for row in self.workspaces:
            if row["id"] == ws_id:
                row["thread_id"] = thread_id
                row["workbench_chat_id"] = workbench_chat_id
                return row
        raise RuntimeError("not found")

    async def stop_workspace(self, ws_id, reason="closed", *, notice=True):
        for row in self.workspaces:
            if row["id"] == ws_id:
                row["running"] = False
                if notice:
                    self.notices.append(
                        {
                            "workbench_chat_id": row.get("workbench_chat_id") or 0,
                            "thread_id": row.get("thread_id") or 0,
                            "text": f"工作臺「{row.get('name')}」已關（{reason}）。",
                        }
                    )
                return row
        raise RuntimeError("not found")

    async def pop_notices(self):
        out = list(self.notices)
        self.notices = []
        return {"notices": out}

    async def start_job(self, chat_id, messages, model):
        text = messages[0]["content"]
        if text == "/stop":
            return {
                "job_id": None,
                "stopped": True,
                "killed": False,
                "text": "這個對話目前沒有執行中的背景工作。",
            }
        self.prompts.append(text)
        self.chat_ids.append(chat_id)
        self.n += 1
        job_id = self.job_id if self.n == 1 else "d" * 32
        self.started.set()
        return {"job_id": job_id, "stopped": False, "text": None}


class FakeTodos:
    def __init__(self):
        self.todos = [{"identifier": "STD-12", "title": "修 nginx"}]
        self.ran: list[str] = []
        self.deleted: list[str] = []

    async def queue(self):
        return {"todos": list(self.todos), "in_progress": [], "in_review": [], "active_runs": []}

    async def run(self, ident: str, model: str | None = None):
        self.ran.append(ident)
        return {"message": f"已開始執行 {ident}", "run": {"id": "run-1"}}

    async def delete(self, ident: str):
        self.deleted.append(ident)
        self.todos = [t for t in self.todos if t["identifier"] != ident]
        return {"deleted": ident, "message": f"已刪除 {ident}"}


def private_message(user_id: int, text: str, update_id: int = 1) -> dict:
    return {
        "update_id": update_id,
        "message": {
            "message_id": update_id,
            "chat": {"id": user_id, "type": "private"},
            "from": {"id": user_id},
            "text": text,
        },
    }


def private_reply(
    user_id: int,
    text: str,
    replied_text: str,
    *,
    replied_from_bot: bool = True,
    update_id: int = 1,
    quote: dict | None = None,
    replied_photo: list[dict] | None = None,
) -> dict:
    upd = private_message(user_id, text, update_id)
    reply: dict = {
        "message_id": 100,
        "chat": {"id": user_id, "type": "private"},
        "from": (
            {"id": 1, "is_bot": True, "first_name": "Cursor"}
            if replied_from_bot
            else {"id": user_id, "is_bot": False, "first_name": "CZ"}
        ),
        "text": replied_text,
    }
    if replied_photo:
        reply.pop("text", None)
        reply["photo"] = replied_photo
        if replied_text:
            reply["caption"] = replied_text
    upd["message"]["reply_to_message"] = reply
    if quote:
        upd["message"]["quote"] = quote
    return upd


def callback_update(user_id: int, data: str, message_id: int = 9) -> dict:
    return {
        "update_id": 99,
        "callback_query": {
            "id": "cq-1",
            "from": {"id": user_id},
            "data": data,
            "message": {"message_id": message_id, "chat": {"id": user_id, "type": "private"}},
        },
    }


class BusyChoiceBotTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        state_file = str(Path(self.tmp.name) / "state.json")
        env = {
            "TELEGRAM_BOT_TOKEN": "token",
            "TELEGRAM_ALLOWED_USERS": "42",
            "BRIDGE_API_KEY": "k",
            "STATE_FILE": state_file,
            "BRIDGE_URL": "http://127.0.0.1:9",
            "STRAWTODO_API_KEY": "std-test",
            "STRAWTODO_API_BASE": "http://127.0.0.1:9",
            "TELEGRAM_ENV_FILE": str(Path(self.tmp.name) / "telegram.env"),
        }
        self.env_patch = patch.dict(os.environ, env, clear=False)
        self.env_patch.start()
        self.bot = Bot()
        self.api = RecordingApi()
        self.bridge = FakeBridge()
        self.todos = FakeTodos()
        self.workers: list[dict] = []
        self.bot.tg.call = self.api.call
        self.bot.bridge = self.bridge
        self.bot.todos = self.todos
        self.bot.spawn_worker = lambda job_id, tg_chat_id, status_id, user_key, thread_id=0: self.workers.append(
            {
                "job_id": job_id,
                "tg_chat_id": tg_chat_id,
                "status_id": status_id,
                "user_key": user_key,
                "thread_id": thread_id,
            }
        )

    async def asyncTearDown(self):
        await self.bot.close()
        self.env_patch.stop()
        self.tmp.cleanup()

    async def test_ex_media_dispatches_without_buffer_notice_with_persona(self):
        media_messages = (
            {"photo": [{"file_id": "photo"}]},
            {"document": {"file_id": "doc", "file_name": "note.pdf"}},
            {"sticker": {"file_id": "sticker"}},
            {"voice": {"file_id": "voice"}},
            {"audio": {"file_id": "audio"}},
            {"video": {"file_id": "video"}},
            {"animation": {"file_id": "animation"}},
        )
        for media in media_messages:
            with self.subTest(media=next(iter(media))):
                self.bot.state.clear_active("42")
                self.api.calls.clear()
                update = private_message(42, "", 1)
                update["message"].update(media)
                attachment = {"type": "file_attachment", "path": "/tmp/test-media"}
                content = [{"type": "text", "text": "媒體內容"}, attachment]
                with (
                    patch("bot.is_ex_profile", return_value=True),
                    patch("bot.immersive", return_value=True),
                    patch("bot.chat_prefix_if_active", return_value="角色上下文\n媒體內容") as prefix,
                    patch.object(self.bot, "build_content", AsyncMock(return_value=content)),
                ):
                    await self.bot.handle_update(update)
                prefix.assert_called_once()
                self.assertEqual(prefix.call_args.args[-1], "媒體內容")
                self.assertEqual(self.bridge.prompts[-1], [
                    {"type": "text", "text": "角色上下文\n媒體內容"}, attachment,
                ])
                self.assertEqual(self.bot.state.attachment_buffer_count("42", 42, 0), 0)
                self.assertNotIn("sendMessage", self.api.methods())

    async def test_normal_media_still_buffers_and_merges_with_next_text(self):
        update = private_message(42, "", 1)
        update["message"]["photo"] = [{"file_id": "photo"}]
        attachment = {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}}
        with (
            patch("bot.is_ex_profile", return_value=False),
            patch.object(self.bot, "build_content", AsyncMock(return_value=[attachment])),
        ):
            await self.bot.handle_update(update)
        self.assertEqual(self.bridge.prompts, [])
        self.assertEqual(self.bot.state.attachment_buffer_count("42", 42, 0), 1)
        self.assertIn("已暫存", self.api.last("sendMessage")["text"])
        with patch("bot.is_ex_profile", return_value=False):
            await self.bot.handle_update(private_message(42, "看看這張", 2))
        self.assertEqual(self.bridge.prompts, [[attachment, {"type": "text", "text": "看看這張"}]])

    async def test_ex_text_keeps_persona_prefix(self):
        with (
            patch("bot.is_ex_profile", return_value=True),
            patch("bot.immersive", return_value=True),
            patch("bot.chat_prefix_if_active", return_value="角色上下文\n嗨") as prefix,
        ):
            await self.bot.handle_update(private_message(42, "嗨", 1))
        prefix.assert_called_once()
        self.assertEqual(prefix.call_args.args[-1], "嗨")
        self.assertEqual(self.bridge.prompts, ["角色上下文\n嗨"])

    async def test_second_message_auto_injects(self):
        await self.bot.handle_update(private_message(42, "第一則", 1))
        self.assertTrue(self.bot.state.is_busy("42"))
        self.assertEqual(self.bridge.prompts, ["第一則"])

        self.assertEqual(self.workers[0]["job_id"], "c" * 32)
        await self.bot.handle_update(private_message(42, "第二則要修 telegram", 2))
        notice = self.api.last("sendMessage")
        self.assertIn("結束後接著做", notice["text"])
        self.assertNotIn("放入會議提示", notice["text"])
        self.assertEqual(self.bot.state.chat("42")["inject_queue"][0]["content"], "第二則要修 telegram")
        self.assertEqual(self.bridge.prompts, ["第一則"])

    async def test_busy_ex_keeps_persona_in_queued_message_and_sends_no_notice(self):
        with patch("bot.is_ex_profile",return_value=True), patch("bot.immersive",return_value=True), patch(
            "bot.chat_prefix_if_active",side_effect=lambda bot_id,user,text:"人物設定\n"+text
        ):
            await self.bot.handle_update(private_message(42,"第一則",1))
            await self.bot.handle_update(private_message(42,"第二則",2))
        queued=self.bot.state.chat("42")["inject_queue"]
        self.assertEqual(queued[0]["content"],"人物設定\n第二則")
        self.assertNotIn("sendMessage",self.api.methods())

    async def test_todo_is_not_available(self):
        await self.bot.handle_update(private_message(42, "/todo", 3))
        listed = self.api.last("sendMessage")
        self.assertIn("只提供 Claude Code", listed["text"])
        self.assertEqual(self.todos.ran, [])

    async def test_todo_while_chat_busy_is_not_available(self):
        await self.bot.handle_update(private_message(42, "第一則", 1))
        await self.bot.handle_update(private_message(42, "/todo", 2))
        listed = self.api.last("sendMessage")
        self.assertIn("只提供 Claude Code", listed["text"])
        self.assertEqual(self.bridge.prompts, ["第一則"])
        self.assertEqual(self.bot.state.chat("42")["inject_queue"], [])

    async def test_todo_callback_is_rejected(self):
        await self.bot.handle_update(callback_update(42, "x:STD-12"))
        self.assertEqual(self.todos.deleted, [])

    async def test_dispatch_returns_without_waiting_for_worker(self):
        await self.bot.handle_update(private_message(42, "修 telegram", 1))
        self.assertEqual(self.bridge.prompts, ["修 telegram"])
        self.assertEqual(len(self.workers), 1)
        self.assertEqual(self.bot.state.chat("42")["active_job"]["job_id"], "c" * 32)
        self.assertEqual(self.api.last("sendMessage")["text"], "Claude Code 處理中…")

    async def test_recover_reattaches_active_job(self):
        self.bot.state.set_active("42", "e" * 32, 42, 9)
        n = self.bot.recover_undelivered()
        self.assertEqual(n, 1)
        self.assertEqual(self.workers[-1]["job_id"], "e" * 32)

    async def test_stop_clears_stale_busy_when_nothing_running(self):
        self.bot.state.set_active("42", "f" * 32, 42, 3)
        await self.bot.handle_update(private_message(42, "/stop", 8))
        self.assertFalse(self.bot.state.is_busy("42"))
        self.assertIn("沒有執行中", self.api.last("sendMessage")["text"])
        self.assertEqual(self.workers, [])

    async def test_new_rotates_claude_chat_session(self):
        await self.bot.handle_update(private_message(42, "/new", 4))
        self.assertTrue(self.bridge.rotated)
        self.assertIn("已開新 Claude Code 對話", self.api.last("sendMessage")["text"])
        self.assertIn("共用記憶沒動", self.api.last("sendMessage")["text"])

    async def test_status_mentions_resident(self):
        await self.bot.handle_update(private_message(42, "/status", 5))
        text = self.api.last("sendMessage")["text"]
        self.assertIn("常駐 session", text)
        self.assertIn("ses-test", text)
        self.assertIn("調度：並行｜進行中 2", text)

    async def test_usage_shows_plan_meters(self):
        await self.bot.handle_update(private_message(42, "/usage", 6))
        text = self.api.last("sendMessage")["text"]
        self.assertIn("Cursor 用量 · Pro", text)
        self.assertIn("含額", text)
        self.assertIn("58%", text)

    async def test_reply_to_assistant_is_attached_to_prompt(self):
        await self.bot.handle_update(
            private_reply(42, "修這個", "先前建議重啟服務。", quote={"text": "重啟服務"})
        )
        prompt = self.bridge.prompts[0]
        self.assertIn(REPLY_CONTEXT_MARK, prompt)
        self.assertIn("來源：助理", prompt)
        self.assertIn("先前建議重啟服務。", prompt)
        self.assertIn("引用片段：", prompt)
        self.assertIn("重啟服務", prompt)
        self.assertIn(REPLY_BODY_MARK, prompt)
        self.assertIn("修這個", prompt)
        self.assertTrue(prompt.endswith("修這個") or prompt.split(REPLY_BODY_MARK, 1)[1].strip() == "修這個")

    async def test_plain_message_has_no_reply_block(self):
        await self.bot.handle_update(private_message(42, "一般訊息"))
        self.assertEqual(self.bridge.prompts, ["一般訊息"])
        self.assertNotIn(REPLY_CONTEXT_MARK, self.bridge.prompts[0])

    async def test_reply_context_survives_busy_queue(self):
        await self.bot.handle_update(private_message(42, "第一則", 1))
        await self.bot.handle_update(private_reply(42, "接著修這句", "上一則助理回覆", update_id=2))
        queued = self.bot.state.chat("42")["inject_queue"][0]["content"]
        self.assertIn("上一則助理回覆", queued)
        self.assertIn("接著修這句", queued)

    async def test_placeholder_send_failure_still_dispatches(self):
        class FlakyApi(RecordingApi):
            async def call(self, method: str, **params):
                if method == "sendMessage" and params.get("text") == STATUS_PLACEHOLDER:
                    raise httpx.ConnectError("start_tls")
                return await super().call(method, **params)

        self.api = FlakyApi()
        self.bot.tg.call = self.api.call
        await self.bot.handle_update(private_message(42, "修 telegram", 1))
        self.assertEqual(self.bridge.prompts, ["修 telegram"])
        self.assertEqual(self.workers[0]["job_id"], "c" * 32)
        self.assertEqual(self.bot.state.chat("42")["active_job"]["job_id"], "c" * 32)
        self.assertFalse(self.bot.state.chat("42")["active_job"]["job_id"] == PENDING_JOB_ID)

    async def test_dispatch_exception_clears_stuck_pending(self):
        async def boom(*_a, **_k):
            raise RuntimeError("bridge down")

        self.bridge.start_job = boom
        await self.bot._safe_handle(private_message(42, "會卡住嗎", 1))
        self.assertFalse(self.bot.state.is_busy("42"))
        self.assertIn("Claude Code 橋接失敗", self.api.last("sendMessage")["text"])

    async def test_safe_handle_clears_pending_after_non_transient_crash(self):
        async def boom(*_a, **_k):
            raise RuntimeError("send exploded")

        self.bot.send = boom
        await self.bot._safe_handle(private_message(42, "炸了", 1))
        self.assertFalse(self.bot.state.is_busy("42"))
        self.assertEqual(self.bridge.prompts, [])

    async def test_stale_pending_does_not_block_new_message(self):
        self.bot.state.set_active("42", PENDING_JOB_ID, 42, None)
        with patch("bot.PENDING_STALE_SEC", 0):
            await self.bot.handle_update(private_message(42, "下一則", 2))
        self.assertEqual(self.bridge.prompts, ["下一則"])
        self.assertEqual(self.bot.state.chat("42")["active_job"]["job_id"], "c" * 32)

    async def test_recover_clears_pending_placeholder(self):
        self.bot.state.set_active("42", PENDING_JOB_ID, 42, None)
        n = self.bot.recover_undelivered()
        self.assertEqual(n, 0)
        self.assertFalse(self.bot.state.is_busy("42"))
        self.assertEqual(self.workers, [])

    async def test_txt_document_upload(self):
        async def fake_download(file_id):
            self.assertEqual(file_id, "doc-txt")
            return "hello from txt\n".encode(), "txt"

        self.bot.tg.download_file = fake_download
        await self.bot.handle_update(
            {
                "update_id": 50,
                "message": {
                    "message_id": 50,
                    "chat": {"id": 42, "type": "private"},
                    "from": {"id": 42},
                    "document": {
                        "file_id": "doc-txt",
                        "file_name": "sample.txt",
                        "mime_type": "text/plain",
                        "file_size": 32,
                    },
                    "caption": "幫我看這份",
                },
            }
        )
        prompt = self.bridge.prompts[0]
        self.assertIsInstance(prompt, str)
        self.assertIn("sample.txt", prompt)
        self.assertIn("hello from txt", prompt)
        self.assertIn("幫我看這份", prompt)

    async def test_binary_document_becomes_file_attachment(self):
        async def fake_download(file_id):
            self.assertEqual(file_id, "doc-pdf")
            return b"%PDF-1.4", "pdf"

        self.bot.tg.download_file = fake_download
        await self.bot.handle_update(
            {
                "update_id": 51,
                "message": {
                    "message_id": 51,
                    "chat": {"id": 42, "type": "private"},
                    "from": {"id": 42},
                    "document": {
                        "file_id": "doc-pdf",
                        "file_name": "x.pdf",
                        "mime_type": "application/pdf",
                        "file_size": 8,
                    },
                    "caption": "幫我看 PDF",
                },
            }
        )
        content = self.bridge.prompts[0]
        self.assertIsInstance(content, list)
        attach = next(part for part in content if part.get("type") == "file_attachment")
        self.assertIn("x.pdf", attach.get("name", ""))
        self.assertTrue(Path(attach["path"]).is_file())
        Path(attach["path"]).unlink(missing_ok=True)
        Path(attach["path"]).parent.rmdir()
        self.assertIn("幫我看 PDF", content[0]["text"])

    async def test_reply_to_photo_downloads_image(self):
        async def fake_download(file_id):
            return b"jpeg-bytes", "jpg"

        self.bot.tg.download_file = fake_download
        await self.bot.handle_update(
            private_reply(
                42,
                "這張哪裡錯",
                "截圖",
                replied_photo=[{"file_id": "small"}, {"file_id": "large"}],
            )
        )
        prompt = self.bridge.prompts[0]
        self.assertIsInstance(prompt, list)
        texts = [p.get("text") for p in prompt if p.get("type") == "text"]
        self.assertTrue(any("截圖" in (t or "") for t in texts))
        self.assertTrue(any("這張哪裡錯" in (t or "") for t in texts))
        images = [p for p in prompt if p.get("type") == "image_url"]
        self.assertEqual(len(images), 1)
        self.assertIn("base64,", images[0]["image_url"]["url"])

    async def test_open_without_workbench_explains_setup(self):
        await self.bot.handle_update(private_message(42, "/open 修 SMB", 20))
        text = self.api.last("sendMessage")["text"]
        self.assertIn("工作臺群", text)
        self.assertIn("WORKBENCH_CHAT_ID", text)
        self.assertEqual(self.bridge.workspaces, [])

    async def test_open_without_name_renames_from_first_message(self):
        first = "修 SMB 同步失敗，銀行 captcha 過不了，請對齊 pending import"
        with patch.dict(os.environ, {"WORKBENCH_CHAT_ID": "-100123"}):
            await self.bot.handle_update(private_message(42, "/open", 50))
            self.assertTrue(self.bridge.workspaces[0]["auto_title"])
            self.assertRegex(self.api.last("createForumTopic")["name"], r"^工作臺 \d{1,2}/\d{1,2} \d{2}:\d{2}$")
            await self.bot.handle_update(forum_message(42, first, thread_id=77, update_id=51))
            if self.bot.title_tasks:
                await asyncio.gather(*list(self.bot.title_tasks))
            self.assertEqual(self.bridge.title_prompts, [first])
            titled = self.bridge.workspaces[0]["name"]
            self.assertRegex(titled, r"^修銀行同步 \d{1,2}/\d{1,2} \d{2}:\d{2}$")
            self.assertFalse(self.bridge.workspaces[0]["auto_title"])
            edited = self.api.last("editForumTopic")
            self.assertEqual(edited["message_thread_id"], 77)
            self.assertEqual(edited["name"], titled)
            self.assertNotEqual(edited["name"], first)
            self.assertFalse(is_copy_title(edited["name"], first))
            self.assertEqual(self.bridge.prompts[0], first)
            await self.bot.handle_update(forum_message(42, "第二則不要再改名", thread_id=77, update_id=52))
            if self.bot.title_tasks:
                await asyncio.gather(*list(self.bot.title_tasks))
        edits = [p for m, p in self.api.calls if m == "editForumTopic"]
        self.assertEqual(len(edits), 1)
        self.assertEqual(self.bridge.workspaces[0]["name"], titled)

    async def test_open_with_name_keeps_explicit_title(self):
        with patch.dict(os.environ, {"WORKBENCH_CHAT_ID": "-100123"}):
            await self.bot.handle_update(private_message(42, "/open 修 SMB", 60))
            await self.bot.handle_update(forum_message(42, "主題先做別的事", thread_id=77, update_id=61))
            if self.bot.title_tasks:
                await asyncio.gather(*list(self.bot.title_tasks))
        self.assertRegex(self.bridge.workspaces[0]["name"], r"^修 SMB \d{1,2}/\d{1,2} \d{2}:\d{2}$")
        self.assertEqual(self.bridge.title_prompts, [])
        self.assertFalse(any(m == "editForumTopic" for m, _ in self.api.calls))

    async def test_close_stops_workspace_without_archiving_topic(self):
        with patch.dict(os.environ, {"WORKBENCH_CHAT_ID": "-100123"}):
            await self.bot.handle_update(private_message(42, "/open 修 SMB", 70))
            await self.bot.handle_update(forum_message(42, "/close", thread_id=77, update_id=71))
        self.assertFalse(self.bridge.workspaces[0]["running"])
        self.assertFalse(any(m == "closeForumTopic" for m, _ in self.api.calls))
        self.assertIn("已關", self.api.last("sendMessage")["text"])
        self.assertEqual(self.bridge.notices, [])

    async def test_idle_notice_does_not_archive_topic(self):
        self.bridge.notices.append(
            {
                "workbench_chat_id": -100123,
                "thread_id": 77,
                "text": "工作臺「閒 10/25 15:03」已關（閒置 1 小時）。",
            }
        )
        await self.bot.drain_workspace_notices()
        self.assertFalse(any(m == "closeForumTopic" for m, _ in self.api.calls))
        self.assertIn("已關", self.api.last("sendMessage")["text"])

    async def test_open_creates_topic_and_topic_does_not_block_dm(self):
        with patch.dict(os.environ, {"WORKBENCH_CHAT_ID": "-100123"}):
            await self.bot.handle_update(private_message(42, "/open 修 SMB", 21))
            self.assertEqual(len(self.bridge.workspaces), 1)
            self.assertEqual(self.bridge.workspaces[0]["thread_id"], 77)
            self.assertTrue(any(m == "createForumTopic" for m, _ in self.api.calls))
            topic_texts = [p["text"] for m, p in self.api.calls if m == "sendMessage" and p.get("message_thread_id") == 77]
            self.assertTrue(any("已開" in t for t in topic_texts))
            self.assertTrue(any("https://t.me/c/123/77" in t for t in topic_texts))
            dm_texts = [p["text"] for m, p in self.api.calls if m == "sendMessage" and not p.get("message_thread_id")]
            self.assertTrue(any("https://t.me/c/123/77" in t for t in dm_texts))
            await self.bot.handle_update(private_message(42, "/ls", 24))
            self.assertIn("https://t.me/c/123/77", self.api.last("sendMessage")["text"])
            await self.bot.handle_update(forum_message(42, "主題先做", thread_id=77, update_id=22))
            await self.bot.handle_update(private_message(42, "主場同時做", 23))
        self.assertEqual(self.bridge.prompts, ["主題先做", "主場同時做"])
        self.assertTrue(self.bridge.chat_ids[0].startswith("tg-ws-"))
        self.assertTrue(self.bridge.chat_ids[1].startswith("tg-"))
        self.assertNotEqual(self.bridge.chat_ids[0], self.bridge.chat_ids[1])
        self.assertEqual(self.workers[0]["thread_id"], 77)
        self.assertEqual(self.workers[1]["thread_id"], 0)
        self.assertTrue(self.bot.state.is_busy(workspace_lane(self.bridge.workspaces[0]["id"])))
        self.assertTrue(self.bot.state.is_busy("42"))

    async def test_open_mentions_replaced_idle_workspace(self):
        self.bridge.next_replaced = {"id": "oldws", "name": "舊場 10/25 15:00", "thread_id": 11}
        with patch.dict(os.environ, {"WORKBENCH_CHAT_ID": "-100123"}):
            await self.bot.handle_update(private_message(42, "/open 新場", 80))
        texts = [p["text"] for m, p in self.api.calls if m == "sendMessage"]
        self.assertTrue(any("已讓位關掉閒置的「舊場 10/25 15:00」" in t for t in texts))

    async def test_workbench_general_is_ignored(self):
        with patch.dict(os.environ, {"WORKBENCH_CHAT_ID": "-100123"}):
            await self.bot.handle_update(forum_message(42, "亂講", thread_id=1, update_id=24))
        self.assertEqual(self.bridge.prompts, [])
        self.assertIn("主題", self.api.last("sendMessage")["text"])

    async def test_forum_message_adopts_workbench(self):
        await self.bot.handle_update(forum_message(42, "在", thread_id=1, update_id=30, chat_id=-100999))
        self.assertEqual(self.bot.state.workbench_id(), -100999)
        self.assertEqual(os.environ.get("WORKBENCH_CHAT_ID"), "-100999")
        self.assertIn("已綁定工作臺群", self.api.last("sendMessage")["text"])

    async def test_forwarded_forum_adopts_and_opens(self):
        upd = private_message(42, "開", 40)
        upd["message"]["forward_from_chat"] = {
            "id": -100777,
            "type": "supergroup",
            "is_forum": True,
            "title": "Cursor 工作臺",
        }
        await self.bot.handle_update(upd)
        self.assertEqual(self.bot.state.workbench_id(), -100777)
        self.assertEqual(len(self.bridge.workspaces), 1)
        self.assertTrue(any(m == "createForumTopic" for m, _ in self.api.calls))

    async def test_my_chat_member_adopts_forum(self):
        await self.bot.handle_update(
            {
                "update_id": 31,
                "my_chat_member": {
                    "chat": {"id": -100888, "type": "supergroup", "is_forum": True, "title": "Cursor 工作臺"},
                    "from": {"id": 42},
                    "new_chat_member": {"status": "administrator", "user": {"is_bot": True}},
                },
            }
        )
        self.assertEqual(self.bot.state.workbench_id(), -100888)
        self.assertIn("已綁定", self.api.last("sendMessage")["text"])


class ThreadHelperTests(unittest.TestCase):
    def test_topic_thread_id_skips_general(self):
        self.assertEqual(topic_thread_id({"message_thread_id": 1}), 0)
        self.assertEqual(topic_thread_id({"message_thread_id": 77}), 77)
        self.assertEqual(topic_thread_id({}), 0)

    def test_topic_title_is_generated_brief_not_copy(self):
        src = "修 SMB 同步失敗，銀行 captcha 過不了，請對齊 pending import"
        when = datetime(2026, 10, 25, 15, 3, tzinfo=ZoneInfo("Asia/Taipei"))
        self.assertEqual(sanitize_generated_topic_title("修銀行同步", src, now=when), "修銀行同步 10/25 15:03")
        self.assertEqual(sanitize_generated_topic_title(src, src, now=when), "")
        self.assertEqual(sanitize_generated_topic_title(src[:28], src, now=when), "")
        self.assertTrue(is_placeholder_topic_name("工作臺"))
        self.assertTrue(is_placeholder_topic_name("新工作臺"))
        self.assertTrue(is_placeholder_topic_name("工作臺 14:53"))
        self.assertTrue(is_placeholder_topic_name("工作臺 10/25 15:03"))
        self.assertFalse(is_placeholder_topic_name("修 SMB"))
        self.assertFalse(is_placeholder_topic_name("修 SMB 10/25 15:03"))
        self.assertTrue(should_auto_title_workspace({"auto_title": True, "name": "工作臺"}))

    def test_forum_topic_url(self):
        self.assertEqual(forum_topic_url(-1004415055594, 77), "https://t.me/c/4415055594/77")
        self.assertEqual(forum_topic_url(-100123, 77), "https://t.me/c/123/77")
        self.assertEqual(forum_topic_url(-100123, 77, username="CursorWorkbench"), "https://t.me/CursorWorkbench/77")
        self.assertEqual(forum_topic_url(-100123, 1), "")
        self.assertEqual(forum_topic_url(42, 77), "")

    def test_forward_and_numeric_id(self):
        self.assertEqual(parse_chat_id_text("-1001234567890"), -1001234567890)
        self.assertEqual(
            forwarded_chat({"forward_from_chat": {"id": -1, "type": "supergroup"}})["id"],
            -1,
        )


def forum_message(user_id: int, text: str, *, thread_id: int, update_id: int = 1, chat_id: int = -100123) -> dict:
    return {
        "update_id": update_id,
        "message": {
            "message_id": update_id,
            "chat": {"id": chat_id, "type": "supergroup", "is_forum": True},
            "from": {"id": user_id},
            "text": text,
            "message_thread_id": thread_id,
            "is_topic_message": thread_id > 1,
        },
    }


if __name__ == "__main__":
    unittest.main()
