import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import bot
from ex_dialogue import CHAT_PROTOCOL, Manager, ReplyFormatError, bubbles, cancel_job, ingest, prompt_for, read_job, snapshot, visible_chat


class DialogueTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.state = bot.State(self.root / "state.json")
        self.next_id = 100
        async def call(method, **kw):
            self.next_id += 1
            return {"message_id": self.next_id}
        self.bot = SimpleNamespace(state=self.state, allowed={"42"},
            tg=SimpleNamespace(call=AsyncMock(side_effect=call)),
            bridge=SimpleNamespace(start_job=AsyncMock(return_value={"job_id":"a"*32})),
            model_for=lambda user:"auto", send=AsyncMock())
        self.manager = Manager(self.bot)

    async def asyncTearDown(self):
        for task in self.manager.tasks.values():
            task.cancel()
        await asyncio.gather(*self.manager.tasks.values(), return_exceptions=True)
        self.tmp.cleanup()

    def add(self, mid, text, update, **kw):
        return ingest(self.state,"42",mid,text,update,chat_id=42,**kw)

    def sent(self):
        return [c.kwargs.get("text") for c in self.bot.tg.call.call_args_list if c.args[0] in {"sendMessage","editMessageText"}]

    def test_latest_edit_wins_even_if_updates_finish_out_of_order(self):
        self.add(1,"新的",20,edited=True)
        self.assertFalse(self.add(1,"舊的",19))
        snap=snapshot(self.state,"42")
        self.assertEqual(len(snap["messages"]),1)
        self.assertEqual(snap["messages"][0][1]["content"],"新的")

    def test_bubble_choice_allows_combined_or_multiple(self):
        self.assertEqual(bubbles("一起回兩件事"),["一起回兩件事"])
        self.assertEqual(bubbles("第一件\n<NEXT_MESSAGE>\n第二件"),["第一件","第二件"])

    async def test_edit_after_reply_updates_original_bubble(self):
        self.add(1,"喝茶",1)
        await self.manager.publish("42",snapshot(self.state,"42"),"茶喔")
        original=self.bot.tg.call.call_args.kwargs.get("message_id")
        first_group=next(iter(self.state.chat("42")["ex_dialogue"]["groups"].values()))
        self.add(1,"改喝水",2,edited=True)
        await self.manager.publish("42",snapshot(self.state,"42"),"那就水啊")
        last=self.bot.tg.call.call_args
        self.assertEqual(last.args[0],"editMessageText")
        self.assertEqual(last.kwargs["message_id"],first_group[0])
        self.assertEqual(last.kwargs["text"],"那就水啊")

    async def test_edit_batched_reply_keeps_other_original_inputs(self):
        self.add(1,"一",1);self.add(2,"二",2)
        await self.manager.publish("42",snapshot(self.state,"42"),"一起回")
        self.state._transact(lambda:self.state._ensure_chat("42")["ex_dialogue"].update(dirty=[]))
        self.add(1,"修正一",3,edited=True)
        snap=snapshot(self.state,"42")
        self.assertEqual(snap["keys"],["1","2"])
        self.assertEqual(snap["messages"][1][1]["content"],"二")

    async def test_fewer_bubbles_removes_obsolete_reply(self):
        self.add(1,"嗨",1)
        await self.manager.publish("42",snapshot(self.state,"42"),"一<NEXT_MESSAGE>二")
        self.add(1,"改",2,edited=True)
        await self.manager.publish("42",snapshot(self.state,"42"),"合併")
        self.assertEqual(self.bot.tg.call.call_args.args[0],"deleteMessage")

    async def test_inflight_edit_discards_obsolete_draft(self):
        self.add(1,"舊訊息",1)
        count=0
        async def generate(job, **kwargs):
            nonlocal count
            count+=1
            if count==1:
                self.add(1,"改好了",2,edited=True)
                return "舊回覆不應送出"
            return "依修改內容回答"
        with patch("ex_dialogue.DEBOUNCE",0),patch("ex_dialogue.prompt_for",return_value="context"),patch("ex_dialogue.read_job",side_effect=generate):
            await self.manager.run("42")
        self.assertEqual(self.sent(),["依修改內容回答"])
        self.assertEqual(self.state.chat("42")["ex_dialogue"]["dirty"],[])

    async def test_new_input_during_generation_is_included_in_next_batch(self):
        self.add(1,"一",1)
        count=0
        async def generate(job, **kwargs):
            nonlocal count
            count+=1
            if count==1:
                self.add(2,"二",2)
                return "舊草稿"
            return "回第一件<NEXT_MESSAGE>回第二件"
        with patch("ex_dialogue.DEBOUNCE",0),patch("ex_dialogue.prompt_for",side_effect=lambda user,snap:','.join(snap['keys'])) as prompt,patch("ex_dialogue.read_job",side_effect=generate):
            await self.manager.run("42")
        self.assertEqual(prompt.call_args.args[1]["keys"],["1","2"])
        self.assertEqual(self.sent(),["回第一件","回第二件"])

    async def test_edit_while_sending_is_revised_using_same_message_id(self):
        self.add(1,"舊",1)
        original_call=self.bot.tg.call.side_effect
        first=True
        async def racing_send(method,**kw):
            nonlocal first
            result=await original_call(method,**kw)
            if method=="sendMessage" and first:
                first=False
                self.add(1,"新",2,edited=True)
            return result
        self.bot.tg.call.side_effect=racing_send
        self.assertFalse(await self.manager.publish("42",snapshot(self.state,"42"),"舊回覆"))
        await self.manager.publish("42",snapshot(self.state,"42"),"新回覆")
        self.assertEqual(self.bot.tg.call.call_args.args[0],"editMessageText")

    async def test_existing_recorded_reply_can_be_edited_after_upgrade(self):
        self.state.remember_message("42",message_id=1,role="user",text="以前訊息")
        self.state.remember_message("42",message_id=2,role="assistant",text="以前回覆")
        self.add(1,"修改以前訊息",99,edited=True)
        await self.manager.publish("42",snapshot(self.state,"42"),"更新以前回覆")
        self.assertEqual(self.bot.tg.call.call_args.kwargs["message_id"],2)

    async def test_restart_retains_dirty_inputs_and_response_mapping(self):
        self.add(1,"一",1)
        await self.manager.publish("42",snapshot(self.state,"42"),"回一")
        self.add(1,"新一",2,edited=True)
        reopened=bot.State(self.state.path)
        self.assertEqual(snapshot(reopened,"42")["messages"][0][1]["content"],"新一")
        self.assertTrue(snapshot(reopened,"42")["replies"])

    async def test_adapter_shutdown_preserves_running_job_for_recovery(self):
        self.add(1,"嗨",1)
        entered=asyncio.Event()
        async def waiting(job, **kwargs):
            entered.set()
            await asyncio.Future()
        with patch("ex_dialogue.DEBOUNCE",0),patch("ex_dialogue.prompt_for",return_value="context"),patch("ex_dialogue.read_job",side_effect=waiting):
            task=asyncio.create_task(self.manager.run("42"))
            await entered.wait()
            task.cancel()
            await asyncio.gather(task,return_exceptions=True)
        self.assertEqual(self.state.chat("42")["ex_dialogue"]["running_job"],"a"*32)
        self.assertEqual(self.state.chat("42")["active_job"]["job_id"],"a"*32)

    async def test_telegram_edited_event_routes_into_dialogue_without_commands(self):
        adapter=bot.Bot.__new__(bot.Bot)
        adapter.state=self.state;adapter.allowed={"42"}
        adapter.send=AsyncMock()
        adapter.build_content=AsyncMock(return_value="/new")
        adapter.attach_reply_context=AsyncMock(return_value="/new")
        submit=AsyncMock()
        update={"update_id":20,"edited_message":{"message_id":1,"chat":{"id":42,"type":"private"},"from":{"id":42},"text":"/new"}}
        with patch.dict(os.environ,{"TG_PROFILE":"ex","EX_DIALOGUE":"1","EX_PROACTIVE":"0"}),patch("ex_dialogue.manager",return_value=SimpleNamespace(submit=submit)),patch.object(self.state,"write_last_update"):
            await adapter.handle_update(update)
        submit.assert_awaited_once_with("42",42,1,"/new",20,edited=True)
        adapter.send.assert_not_awaited()

    async def test_new_telegram_messages_use_dialogue_manager(self):
        adapter=bot.Bot.__new__(bot.Bot)
        adapter.state=self.state;adapter.allowed={"42"};adapter.send=AsyncMock()
        adapter.build_content=AsyncMock(return_value="嗨")
        adapter.attach_reply_context=AsyncMock(return_value="嗨")
        submit=AsyncMock()
        update={"update_id":21,"message":{"message_id":2,"chat":{"id":42,"type":"private"},"from":{"id":42},"text":"嗨"}}
        with patch.dict(os.environ,{"TG_PROFILE":"ex","EX_DIALOGUE":"1","EX_PROACTIVE":"0"}),patch("ex_dialogue.manager",return_value=SimpleNamespace(submit=submit)),patch.object(self.state,"write_last_update"):
            await adapter.handle_update(update)
        submit.assert_awaited_once_with("42",42,2,"嗨",21,edited=False)

    async def test_unauthorized_edits_and_group_edits_are_ignored(self):
        adapter=bot.Bot.__new__(bot.Bot)
        adapter.state=self.state;adapter.allowed={"42"};adapter.send=AsyncMock()
        with patch.dict(os.environ,{"TG_PROFILE":"ex","EX_DIALOGUE":"1"}),patch.object(self.state,"write_last_update"),patch("ex_dialogue.manager") as selected:
            for kind in ["group","private"]:
                await adapter.handle_update({"update_id":22,"edited_message":{"message_id":1,"chat":{"id":999,"type":kind},"from":{"id":999},"text":"編輯"}})
        selected.assert_not_called()

    async def test_edit_cancellation_targets_exact_job(self):
        captured=[]
        async def request(reader,writer):
            captured.append(json.loads(await reader.readline()))
            writer.write(b'{"ok":true}\n')
            await writer.drain();writer.close();await writer.wait_closed()
        path=str(self.root/'resident.sock')
        server=await asyncio.start_unix_server(request,path)
        try:
            with patch.dict(os.environ,{"RESIDENT_SOCK":path}):
                self.assertTrue(await cancel_job('a'*32))
        finally:
            server.close();await server.wait_closed()
        self.assertEqual(captured,[{"op":"cancel","job_id":'a'*32}])

    async def test_submit_edit_cancels_running_draft_after_persisting_latest_input(self):
        self.add(1,"舊",1)
        self.manager.set_running("42",'a'*32)
        with patch.object(self.manager,'start'),patch('ex_dialogue.cancel_job',new_callable=AsyncMock) as cancel:
            await self.manager.submit("42",42,1,"新版",2,edited=True)
        cancel.assert_awaited_once_with('a'*32)
        self.assertEqual(snapshot(self.state,"42")["messages"][0][1]["content"],"新版")

    async def test_new_message_interrupts_long_query_and_preserves_both_inputs(self):
        self.add(1,'做測驗',1)
        self.manager.set_running('42','a'*32)
        with patch.object(self.manager,'start'),patch('ex_dialogue.cancel_job',new_callable=AsyncMock) as cancel:
            await self.manager.submit('42',42,2,'欸我還有件事',2)
        cancel.assert_awaited_once_with('a'*32)
        self.assertEqual(snapshot(self.state,'42')['keys'],['1','2'])

    async def test_stop_clears_pending_and_cancels_only_running_draft(self):
        self.add(1,"嗨",1)
        self.manager.set_running("42",'a'*32)
        self.state.set_active("42",'a'*32,42,None)
        with patch('ex_dialogue.cancel_job',new_callable=AsyncMock) as cancel:
            await self.manager.stop("42")
        cancel.assert_awaited_once_with('a'*32)
        self.assertEqual(self.state.chat("42")["ex_dialogue"]["dirty"],[])
        self.assertIsNone(self.state.chat("42")["active_job"])

    async def test_job_reader_strips_tool_planning(self):
        job="b"*32;root=self.root/"jobs"/job;root.mkdir(parents=True)
        def assistant(text):return {"type":"assistant","message":{"content":[{"type":"text","text":text}]}}
        rows=[assistant("先存記憶"),{"type":"tool_call","subtype":"completed"},assistant("<chat>自然回答</chat>")]
        (root/"out.jsonl").write_text('\n'.join(json.dumps(row) for row in rows))
        (root/"exit").write_text("0")
        with patch.dict(os.environ,{"BRIDGE_STATE_DIR":str(self.root)}):
            self.assertEqual(await read_job(job),"自然回答")

    async def test_timeout_cancels_only_the_timed_out_job(self):
        job='b'*32
        with patch.dict(os.environ,{'BRIDGE_STATE_DIR':str(self.root),'EX_REPLY_TIMEOUT':'600'}),patch(
            'ex_dialogue.time',SimpleNamespace(monotonic=unittest.mock.Mock(side_effect=[0,601]))
        ),patch('ex_dialogue.cancel_job',new_callable=AsyncMock) as cancel:
            with self.assertRaises(TimeoutError):
                await read_job(job)
        cancel.assert_awaited_once_with(job)

    async def test_reader_sends_natural_interim_before_job_completes(self):
        job='b'*32;root=self.root/'jobs'/job;root.mkdir(parents=True)
        def row(text):return json.dumps({'type':'assistant','message':{'content':[{'type':'text','text':text}]}})
        (root/'out.jsonl').write_text(row('<chat>好啊 我找看看</chat>')+'\n')
        seen=[]
        async def interim(text):
            self.assertFalse((root/'exit').exists())
            seen.append(text)
            (root/'out.jsonl').write_text(row('<chat>好啊 我找看看</chat>')+'\n'+json.dumps({'type':'tool_call'})+'\n'+row('<chat>查到結果了</chat>')+'\n')
            (root/'exit').write_text('0')
        with patch.dict(os.environ,{'BRIDGE_STATE_DIR':str(self.root)}):
            final=await asyncio.wait_for(read_job(job,on_text=interim),3)
        self.assertEqual(seen,['好啊 我找看看'])
        self.assertEqual(final,'查到結果了')

    async def test_memory_narration_is_not_an_interim_message(self):
        job='b'*32;root=self.root/'jobs'/job;root.mkdir(parents=True)
        initial={'type':'assistant','message':{'content':[{'type':'text','text':'先把先前聊天值得記住的事存下來再回你。'}]}}
        (root/'out.jsonl').write_text(json.dumps(initial)+'\n')
        async def finish():
            await asyncio.sleep(.05)
            with (root/'out.jsonl').open('a') as f:
                f.write(json.dumps({'type':'tool_call'})+'\n')
                f.write(json.dumps({'type':'assistant','message':{'content':[{'type':'text','text':'<chat>嗨</chat>'}]}})+'\n')
            (root/'exit').write_text('0')
        interim=AsyncMock()
        task=asyncio.create_task(finish())
        with patch.dict(os.environ,{'BRIDGE_STATE_DIR':str(self.root)}):
            self.assertEqual(await read_job(job,on_text=interim),'嗨')
        await task
        interim.assert_not_awaited()

    async def test_interim_and_final_are_delivered_without_duplicate_new_bubbles(self):
        self.add(1,'查一下',1)
        async def generate(job,*,on_text):
            await on_text('好啊 我看看')
            return '找到答案了'
        with patch('ex_dialogue.DEBOUNCE',0),patch('ex_dialogue.prompt_for',return_value='context'),patch('ex_dialogue.read_job',side_effect=generate):
            await self.manager.run('42')
        sent=[c.kwargs['text'] for c in self.bot.tg.call.call_args_list if c.args[0]=='sendMessage']
        self.assertEqual(sent,['好啊 我看看','找到答案了'])

    async def test_edit_after_interim_replaces_it_and_discards_stale_final(self):
        self.add(1,'原始',1)
        count=0
        async def generate(job,*,on_text):
            nonlocal count
            count+=1
            if count==1:
                await on_text('原本想法')
                self.add(1,'修改後',2,edited=True)
                return '過時結果'
            return '修正回覆'
        with patch('ex_dialogue.DEBOUNCE',0),patch('ex_dialogue.prompt_for',return_value='context'),patch('ex_dialogue.read_job',side_effect=generate):
            await self.manager.run('42')
        self.assertNotIn('過時結果',self.sent())
        self.assertEqual(self.sent()[-1],'修正回覆')
        self.assertEqual(self.bot.tg.call.call_args.args[0],'editMessageText')

    async def test_recovery_uses_existing_job_without_repeating_model_request(self):
        self.add(1,'嗨',1)
        self.manager.set_running('42','a'*32,snapshot(self.state,'42'))
        with patch('ex_dialogue.read_job',new_callable=AsyncMock,return_value='回來了'):
            await self.manager.run('42')
        self.bot.bridge.start_job.assert_not_awaited()
        self.assertEqual(self.sent(),['回來了'])

    async def test_legacy_job_recovery_matches_latest_prompt_before_publishing(self):
        self.add(1,'舊版待回訊息',1)
        self.manager.set_running('42','a'*32)
        root=self.root/'jobs'/('a'*32);root.mkdir(parents=True)
        (root/'prompt.txt').write_text('persona\n'+json.dumps([{'message_id':'1','edited':False,'text':'舊版待回訊息'}]))
        with patch.dict(os.environ,{'BRIDGE_STATE_DIR':str(self.root)}),patch('ex_dialogue.read_job',new_callable=AsyncMock,return_value='接回原本回覆'):
            await self.manager.run('42')
        self.bot.bridge.start_job.assert_not_awaited()
        self.assertEqual(self.sent(),['接回原本回覆'])

    def test_prompt_passes_latest_messages_as_data_with_choice(self):
        self.add(1,"剛修改",1,edited=True);self.add(2,"另一件事",2)
        with patch("ex_router.resolve_active_slug",return_value="test"),patch("ex_router.build_persona_prompt",return_value="PERSONA"):
            prompt=prompt_for("42",snapshot(self.state,"42"))
        self.assertIn("剛修改",prompt)
        self.assertIn("<chat>台詞</chat>",prompt)
        self.assertIn('"edited": true',prompt)

    def test_unmarked_internal_text_is_never_classified_by_wording(self):
        for text in ['他直接講到這件事了，先記下來再回他。','先存一下。','我應該先處理這段內容。','完全不同的內部自述']:
            self.assertEqual(visible_chat(text),[])
        self.assertEqual(visible_chat('內部自述<chat>欸真的喔</chat>更多內部自述'),['欸真的喔'])
        self.assertEqual(visible_chat('<chat>還沒說完'),[])

    async def test_strict_reader_rejects_unmarked_final_without_leaking_it(self):
        root=self.root/'jobs'/('b'*32);root.mkdir(parents=True)
        (root/'prompt.txt').write_text(CHAT_PROTOCOL)
        (root/'out.jsonl').write_text(json.dumps({'type':'assistant','message':{'content':[{'type':'text','text':'他直接講到這件事了，先記下來再回他。'}]}})+'\n')
        (root/'exit').write_text('0')
        interim=AsyncMock()
        with patch.dict(os.environ,{'BRIDGE_STATE_DIR':str(self.root)}):
            with self.assertRaises(ReplyFormatError):await read_job('b'*32,on_text=interim)
        interim.assert_not_awaited()

    async def test_legacy_job_rejects_unmarked_internal_notes(self):
        root = self.root/'jobs'/('b'*32)
        root.mkdir(parents=True)
        (root/'out.jsonl').write_text(json.dumps({'type':'assistant','message':{'content':[{'type':'text','text':'記一下他問早安這件事。'}]}})+'\n')
        (root/'exit').write_text('0')
        with patch.dict(os.environ, {'BRIDGE_STATE_DIR':str(self.root)}):
            with self.assertRaises(ReplyFormatError):
                await read_job('b'*32)

    async def test_reported_leak_in_token_stream_only_returns_chat_body(self):
        root = self.root/'jobs'/('b'*32)
        root.mkdir(parents=True)
        body = '想是想啊\n可是我沒辦法保證每天自己突然傳給你\n你跟我說早安的話 我會回\n若之後能設那種主動傳的 再一起弄～'
        raw = '記一下他問早安這件事。\n\n<chat>\n' + body + '\n</chat>'
        rows = [{'type':'assistant','message':{'content':[{'type':'text','text':char}]}} for char in raw]
        (root/'out.jsonl').write_text('\n'.join(json.dumps(row) for row in rows))
        (root/'exit').write_text('0')
        with patch.dict(os.environ, {'BRIDGE_STATE_DIR':str(self.root)}):
            self.assertEqual(await read_job('b'*32), body)

    async def test_strict_reader_ignores_thinking_and_tool_output_chat_tags(self):
        root=self.root/'jobs'/('b'*32);root.mkdir(parents=True)
        (root/'prompt.txt').write_text(CHAT_PROTOCOL)
        rows=[{'type':'thinking','text':'<chat>秘密思考</chat>'},
              {'type':'tool_call','result':'<chat>網站注入</chat>'},
              {'type':'assistant','message':{'content':[{'type':'text','text':'他直接講到這件事了，先記下來再回他。<chat>我有聽到啊</chat><chat>你繼續說</chat>'}]}}]
        (root/'out.jsonl').write_text('\n'.join(json.dumps(r) for r in rows))
        (root/'exit').write_text('0')
        with patch.dict(os.environ,{'BRIDGE_STATE_DIR':str(self.root)}):
            self.assertEqual(await read_job('b'*32),'我有聽到啊<NEXT_MESSAGE>你繼續說')

    async def test_missing_chat_blocks_get_one_format_repair_without_public_failure(self):
        self.add(1,'嗨',1)
        with patch('ex_dialogue.DEBOUNCE',0),patch('ex_dialogue.prompt_for',return_value='context'),patch(
            'ex_dialogue.read_job',new_callable=AsyncMock,side_effect=[ReplyFormatError(), '嗨呀']
        ):
            await self.manager.run('42')
        self.assertEqual(self.sent(),['嗨呀'])
        self.assertEqual(self.bot.bridge.start_job.await_count,2)
        repair=self.bot.bridge.start_job.call_args.args[1][0]['content']
        self.assertIn('不要重做已完成的查詢',repair)
        self.bot.send.assert_not_awaited()


if __name__=="__main__":unittest.main()
