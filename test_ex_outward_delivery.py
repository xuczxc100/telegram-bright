import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock,patch

import deliver
from ex_dialogue import CHAT_PROTOCOL


class OutwardDeliveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.root=Path(self.tmp.name)
        self.job='b'*32
        self.jobdir=self.root/self.job;self.jobdir.mkdir()
        (self.jobdir/'prompt.txt').write_text(CHAT_PROTOCOL)
        self.env=patch.dict('os.environ',{'TG_PROFILE':'ex'});self.env.start()
        self.jobs=patch.object(deliver,'JOBS_DIR',self.root);self.jobs.start()
        self.state=patch.object(deliver,'STATE_FILE',self.root/'state.json');self.state.start()

    def tearDown(self):
        self.state.stop();self.jobs.stop();self.env.stop();self.tmp.cleanup()

    def write(self,text):
        (self.jobdir/'out.jsonl').write_text(json.dumps({'type':'assistant','message':{'content':[{'type':'text','text':text}]}})+'\n')

    async def test_proactive_worker_never_sends_unmarked_narration(self):
        leak='他直接講到這件事了，先記下來再回他。'
        self.write(leak)
        tg=SimpleNamespace(call=AsyncMock(return_value={'message_id':1}))
        publisher=deliver.LivePublisher(tg,chat_id=42,status_id=0,user_key='42',job_id=self.job)
        await publisher.push(leak,final=True)
        tg.call.assert_not_awaited()
        self.assertEqual(deliver.finalize_delivery_text(leak,job_id=self.job),'')
        self.write(leak+'<chat>欸 我剛想到一件事</chat>')
        await publisher.push(leak,final=True)
        tg.call.assert_awaited_once()
        self.assertEqual(tg.call.call_args.kwargs['text'],'欸 我剛想到一件事')

    async def test_legacy_worker_without_protocol_never_falls_back_to_raw_text(self):
        for prompt in (None, '舊任務，沒有格式版本'):
            with self.subTest(prompt=prompt):
                path = self.jobdir/'prompt.txt'
                if prompt is None:
                    path.unlink(missing_ok=True)
                else:
                    path.write_text(prompt)
                leak = '記一下他問早安這件事。'
                self.write(leak)
                tg = SimpleNamespace(call=AsyncMock(return_value={'message_id':1}))
                publisher = deliver.LivePublisher(tg,chat_id=42,status_id=0,user_key='42',job_id=self.job)
                await publisher.push(leak,final=True)
                tg.call.assert_not_awaited()
                self.assertEqual(deliver.finalize_delivery_text(leak,job_id=self.job),'')
                self.write(leak+'<chat>想是想啊</chat>')
                await publisher.push(leak,final=True)
                self.assertEqual(tg.call.call_args.kwargs['text'],'想是想啊')
                self.assertEqual(deliver.finalize_delivery_text(leak,job_id=self.job),'想是想啊')

    def test_normal_bot_does_not_use_ex_output_protocol(self):
        self.write('正常工作回覆')
        with patch.dict('os.environ',{'TG_PROFILE':''}):
            self.assertIsNone(deliver.outward_job_text(self.job))


if __name__=='__main__':unittest.main()
