import io
import json
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import api_check


def reply(status, **body):
    response = Mock(status_code=status, headers={"content-type": "application/json"})
    response.json.return_value = body
    return response


class RecoveryCheckTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.status = root / "data" / "api_status.json"
        self.trigger = root / ".trigger"
        self.enterContext(patch.multiple(api_check, ROOT=root, DATA=self.status.parent, KEY="fixture"))
        self.enterContext(patch.object(api_check.time, "sleep"))
        self.get = self.enterContext(patch.object(api_check.requests, "get"))
        self.output = self.enterContext(redirect_stdout(io.StringIO()))

    def check_status(self):
        self.assertEqual(api_check.main(), 0)
        return json.loads(self.status.read_text("utf-8"))

    def test_discontinued(self):
        self.get.return_value = reply(410, code="service_discontinued")
        self.trigger.write_text("manual", encoding="utf-8")
        first = self.check_status()
        self.assertEqual(first["reason"], "service_discontinued")
        self.assertFalse(first["ok"])
        self.assertFalse(first["recovered"])
        self.assertEqual(first["by_id"]["status"], 410)
        self.assertEqual(self.check_status(), first)
        self.get.assert_called_once()
        self.assertFalse(self.get.call_args.kwargs["allow_redirects"])
        self.assertEqual(self.trigger.read_text("utf-8"), "manual")
        self.assertNotIn("1時間後", self.output.getvalue())

    def test_shutdown_during_search_skips_timeline(self):
        self.get.side_effect = [reply(200), reply(410, code="service_discontinued")]
        self.assertEqual(self.check_status()["reason"], "service_discontinued")
        self.assertEqual(self.get.call_count, 2)

    def test_code_alone_does_not_disable_future_checks(self):
        self.get.side_effect = [reply(200, code="service_discontinued"), reply(200), reply(200)]
        self.assertNotIn("reason", self.check_status())
        self.assertEqual(self.get.call_count, 3)

    def test_discontinued_after_nonempty_search(self):
        self.get.side_effect = [reply(200), reply(200, tweets=[{}]), reply(410, code="service_discontinued")]
        self.assertFalse(self.check_status()["recovered"])
        self.assertFalse(self.trigger.exists())

    def test_light_probe_can_detect_shutdown(self):
        self.status.parent.mkdir()
        self.status.write_text('{"ok": true}', encoding="utf-8")
        self.get.return_value = reply(410, code="service_discontinued")
        result = self.check_status()
        self.assertTrue(result["light"])
        self.assertEqual(result["reason"], "service_discontinued")
        self.assertFalse(result["ok"])

    def test_other_gone_and_empty_results_still_allow_recovery(self):
        self.get.side_effect = [
            reply(410, code="post_gone"), reply(200), reply(200),
            reply(200), reply(200), reply(200, data={"tweets": [{}]}),
        ]
        self.assertFalse(self.check_status()["ok"])
        self.assertTrue(self.check_status()["recovered"])
        self.assertTrue(self.trigger.exists())
