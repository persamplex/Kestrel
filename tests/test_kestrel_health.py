import unittest
from unittest.mock import MagicMock, patch
from aiohttp.test_utils import TestClient, TestServer
from chatgpt_web2api.api_server import APIServer
from chatgpt_web2api.config import Config

class HealthTests(unittest.IsolatedAsyncioTestCase):
    async def test_invalid_requests_never_verify_service(self):
        driver=MagicMock()
        driver.is_connected=True
        cfg=Config()
        cfg.server.api_keys=['fixture']
        cfg.server.require_api_key=True
        api=APIServer(cfg,driver)
        api._warm_enabled=False
        headers={'Authorization':'Bearer fixture'}
        with patch('urllib.request.build_opener') as opener:
            opener.return_value.open.return_value.__enter__.return_value.status=200
            async with TestClient(TestServer(api.app)) as client:
                for body in [[],None,42,{'messages':'bad'},{'messages':[1]},{'messages':[{'role':'user','content':'fixture'}],'stream':'false'},{'messages':[{'role':'user','content':'fixture'}],'metadata':'bad'}]:
                    if body is None:
                        r=await client.post('/v1/chat/completions',data='null',headers={**headers,'Content-Type':'application/json'})
                    else:
                        r=await client.post('/v1/chat/completions',json=body,headers=headers)
                    self.assertEqual(r.status,400,body)
                d=await (await client.get('/health',headers=headers)).json()
                self.assertEqual(d['status'],'starting')
                self.assertTrue(d['ready'])
                self.assertFalse(d['verified_response'])
                self.assertEqual(d['successful_responses'],0)
                driver.navigate_new_chat.assert_not_called()
                api._last_successful_send_at=1
                api._successful_responses=1
                d=await (await client.get('/health',headers=headers)).json()
                self.assertTrue(d['verified_response'])
                self.assertEqual(d['status'],'healthy')
                self.assertEqual(d['successful_responses'],1)
                driver.is_connected=False
                d=await (await client.get('/health',headers=headers)).json()
                self.assertEqual(d['status'],'degraded')
                self.assertFalse(d['ready'])
    async def test_health_respects_configured_optional_key(self):
        cfg=Config()
        cfg.server.api_keys=['fixture']
        cfg.server.require_api_key=False
        api=APIServer(cfg,MagicMock())
        async with TestClient(TestServer(api.app)) as client:
            self.assertEqual((await client.get('/health')).status,401)
