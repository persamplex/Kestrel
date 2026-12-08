import asyncio
import unittest
from unittest.mock import MagicMock,patch
from chatgpt_web2api.navigation_watch import NavigationWatch,retry_seconds
from chatgpt_web2api.identity_listener import IdentityListener
from chatgpt_web2api.cdp_driver import RateLimitError,AuthExpiredError

CID="6b155368-db04-83ed-b6a1-49e50c90eb7d"
URL="https://chatgpt.com/backend-api/conversation/"+CID

class NavigationWatchTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.driver=MagicMock()
        self.driver.target_id="owned"
        self.driver._ws=object()
        self.watch=NavigationWatch(self.driver,CID)
        self.driver._navigation_watch=self.watch
        self.listener=IdentityListener(self.driver)
        self.watch.arm()

    def request(self,url=URL,rid="get",method="GET"):
        self.listener._on_request_will_be_sent({"params":{"requestId":rid,"request":{"url":url,"method":method}}})

    def response(self,url=URL,rid="get",status=429,headers=None):
        self.listener._on_response_received({"params":{"requestId":rid,"response":{
            "url":url,"status":status,"headers":headers or {}}}})

    async def test_real_listener_rate_limit_interrupts_dom_wait(self):
        self.request()
        async def blocked():
            await asyncio.sleep(10)
        task=asyncio.create_task(self.watch.wait(blocked()))
        await asyncio.sleep(0)
        self.response(headers={"rEtRy-AfTeR":"123"})
        with self.assertRaises(RateLimitError) as ctx:await asyncio.wait_for(task,1)
        self.assertEqual(ctx.exception.retry_after,123)
        self.response(status=200)
        with self.assertRaises(RateLimitError):self.watch.check()

    async def test_other_urls_ids_methods_or_socket_ignored(self):
        for url in (URL+"x",URL.replace("chatgpt.com","chatgpt.com.evil"),URL.replace("https:","http:")):
            self.request(url);self.response(url)
        self.request(method="POST");self.response()
        self.request(rid="valid");self.response(rid="unmatched")
        self.assertIsNone(self.watch.status)
        self.driver._ws=object()
        self.response(rid="valid")
        self.assertIsNone(self.watch.status)

    async def test_auth_forbidden_missing_no_wait_or_retry(self):
        for status,exc in ((401,AuthExpiredError),(403,RuntimeError),(404,RuntimeError),(410,RuntimeError)):
            with self.subTest(status=status):
                self.setUp()
                self.request()
                self.response(status=status)
                with self.assertRaises(exc):self.watch.check()

    def test_retry_after(self):
        self.assertEqual(retry_seconds({"Retry-After":"120"}),120)
        self.assertEqual(retry_seconds({}),60)
        self.assertEqual(retry_seconds({"Retry-After":"bad"}),60)
        with patch("chatgpt_web2api.navigation_watch.time.time",return_value=0):
            self.assertEqual(retry_seconds({"Retry-After":"Thu, 01 Jan 1970 00:02:00 GMT"}),120)

    async def test_close_clears_and_disarms(self):
        self.request()
        self.watch.close()
        self.response()
        self.assertIsNone(self.watch.status)
