import asyncio
import unittest
from unittest.mock import AsyncMock, MagicMock

from chatgpt_web2api.model_modes import UI, ModeUnavailable
from chatgpt_web2api.conversation_affinity import PendingToolChats, ConversationHistory
from chatgpt_web2api.dynamic_pool import DynamicPool
from labs.owned_async.test_dynamic import FakeBrowser

def snapshot(effort="instant", route="https://chatgpt.com/c/abc"):
    return {"document":1,"route":route,"id":"active-picker",
            "label":effort,"effort":"none" if effort=="instant" else effort,"closed":True}

class ModeTests(unittest.IsolatedAsyncioTestCase):
    async def test_same_verified_model_does_not_open_or_close_menu(self):
        d=MagicMock()
        ui=UI(d)
        state=snapshot()
        d._verified_family_identity=ui.snapshot_identity(state)
        ui.js=AsyncMock(return_value=state)
        ui.open_family_menu=AsyncMock()
        ui.close_menu=AsyncMock()
        await ui.set_effort("instant")
        ui.open_family_menu.assert_not_awaited()
        ui.close_menu.assert_not_awaited()
        ui.js.assert_awaited_once()

    async def test_changed_request_reads_live_effort_and_uses_slider(self):
        d=MagicMock()
        ui=UI(d)
        old=snapshot()
        d._verified_family_identity=ui.snapshot_identity(old)
        ui.js=AsyncMock(side_effect=[old,False,False,"0",True,True,True,snapshot("medium")])
        ui.open_family_menu=AsyncMock()
        ui.select_radio=AsyncMock()
        ui.open_power=AsyncMock()
        ui.wait=AsyncMock()
        ui.key=AsyncMock()
        ui.close_menu=AsyncMock()
        await ui.set_effort("medium")
        ui.key.assert_awaited_once_with("ArrowRight",39)
        self.assertEqual(d._verified_family_identity,ui.snapshot_identity(snapshot("medium")))

    async def test_conflicting_live_label_and_attribute_never_fast_path(self):
        self.assertIsNone(UI.snapshot_effort({**snapshot("medium"),"effort":"none"}))

    async def test_same_label_new_route_requires_family_verification(self):
        d=MagicMock()
        ui=UI(d)
        d._verified_family_identity=ui.snapshot_identity(snapshot())
        state=snapshot(route="https://chatgpt.com/c/other")
        ui.js=AsyncMock(side_effect=[state,True,True,state])
        ui.open_family_menu=AsyncMock()
        ui.close_menu=AsyncMock()
        await ui.set_effort("instant")
        ui.open_family_menu.assert_awaited_once()

class PinTests(unittest.IsolatedAsyncioTestCase):
    async def test_parent_survives_ttl_and_child_then_releases_after_all_results(self):
        now=[0]
        pins=PendingToolChats(lifetime=1000,clock=lambda:now[0])
        b=FakeBrowser()
        p=DynamicPool(b,capacity=3,warm_spares=1,poll=.005,idle_seconds=60,
                      clock=lambda:now[0],pinned_sessions=pins.protected)
        key="conversation:parent"
        try:
            async with p.lease(session=key,timeout=2) as (parent,_):
                pins.update("parent",[{"role":"user"}],{"tool_calls":[{"id":"a"},{"id":"b"}]})
            now[0]=61
            async with p.lease(session="conversation:child",timeout=2) as (child,_):
                self.assertNotEqual(parent,child)
                await asyncio.sleep(.03)
                self.assertIn(parent,b.tabs)
            async with p.lease(session=key,timeout=2) as (same,_):
                self.assertEqual(same,parent)
                pins.update("parent",[{"role":"assistant"},{"role":"tool","tool_call_id":"a"}],{})
                self.assertIn(key,pins.protected())
                pins.update("parent",[{"role":"assistant"},{"role":"tool","tool_call_id":"b"}],{})
                self.assertNotIn(key,pins.protected())
            now[0]=122
            async with asyncio.timeout(1):
                while parent in b.tabs:
                    await asyncio.sleep(.005)
        finally:
            await p.close()

    async def test_historical_tool_result_does_not_unpin_new_tool(self):
        pins=PendingToolChats()
        pins.update("parent",[],{"tool_calls":[{"id":"a"}]})
        pins.update("parent",[{"role":"tool","tool_call_id":"a"},{"role":"assistant"},{"role":"user"}],{})
        self.assertIn("conversation:parent",pins.protected())
