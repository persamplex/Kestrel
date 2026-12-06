import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from chatgpt_web2api.draft_recovery import archive, recover_plain_draft, draft_probe

class DraftRecoveryTests(unittest.IsolatedAsyncioTestCase):
    def driver(self, reads):
        d=MagicMock()
        d._js_strict=AsyncMock(side_effect=reads)
        d._cdp=AsyncMock(return_value={})
        return d

    async def test_disabled_never_reads_or_mutates(self):
        d=self.driver([])
        with patch("chatgpt_web2api.draft_recovery.enabled", return_value=False):
            self.assertFalse(await recover_plain_draft(d, False))
        d._js_strict.assert_not_called()
        d._cdp.assert_not_called()

    async def test_ineligible_never_archives_or_mutates(self):
        d=self.driver([None])
        with patch("chatgpt_web2api.draft_recovery.enabled", return_value=True), patch("chatgpt_web2api.draft_recovery.archive") as saved:
            self.assertFalse(await recover_plain_draft(d, False))
        saved.assert_not_called()
        d._cdp.assert_not_called()

    async def test_archive_failure_never_mutates(self):
        d=self.driver([{"text":"draft","document":123}])
        with patch("chatgpt_web2api.draft_recovery.enabled", return_value=True), patch("chatgpt_web2api.draft_recovery.archive", side_effect=OSError):
            with self.assertRaises(OSError):
                await recover_plain_draft(d, False)
        d._cdp.assert_not_called()

    async def test_selection_mismatch_never_deletes(self):
        d=self.driver([{"text":"draft","document":123},True,False])
        with patch("chatgpt_web2api.draft_recovery.enabled", return_value=True), patch("chatgpt_web2api.draft_recovery.archive") as saved:
            self.assertFalse(await recover_plain_draft(d, False))
        saved.assert_called_once_with("draft", False)
        self.assertEqual([x.args[1]["key"] for x in d._cdp.await_args_list], ["a","a"])

    async def test_archive_then_delete_and_verify(self):
        d=self.driver([{"text":"draft","document":123},True,True])
        with patch("chatgpt_web2api.draft_recovery.enabled", return_value=True), patch("chatgpt_web2api.draft_recovery.archive") as saved, patch("chatgpt_web2api.draft_recovery.wait_dom", AsyncMock(return_value=True)):
            self.assertTrue(await recover_plain_draft(d, True))
        saved.assert_called_once_with("draft", True)
        self.assertEqual([x.args[1]["key"] for x in d._cdp.await_args_list], ["a","a","Backspace","Backspace"])

    def test_archive_is_private_and_never_overwrites(self):
        with tempfile.TemporaryDirectory() as t:
            p=Path(t)/"drafts"
            archive("test", False, p)
            archive("test", False, p)
            self.assertEqual(len(list(p.iterdir())),2)
            self.assertEqual(p.stat().st_mode & 0o777, 0o700)
            for f in p.iterdir():
                self.assertEqual(f.stat().st_mode & 0o777,0o600)

    def test_guard_has_origin_mode_document_and_attachment_checks(self):
        p=draft_probe(True,123)
        for token in ("chatgpt.com","temporary-chat","timeOrigin!==123","stop-button","attachment","challenge-form"):
            self.assertIn(token,p)
