import unittest
from unittest.mock import Mock, patch

import scheduled


class ScheduledTests(unittest.TestCase):
    @patch("builtins.print", new=Mock())
    @patch.dict("os.environ", {}, clear=True)
    @patch("app.get_current_list", return_value=[{"name":"Test","source":"Demo"}])
    @patch("app.x_session")
    def test_missing_keys_preserve_baseline(self, session, feed):
        store = Mock()
        store.get.return_value = None
        scheduled.monitor(store)
        store.set.assert_called_once()
        store.get.return_value = store.set.call_args.args[1]
        scheduled.monitor(store)
        store.set.assert_called_once()
        session.assert_not_called()

    @patch.dict("os.environ", dict(CONSUMER_KEY="a", CONSUMER_SECRET="b",
                                   ACCESS_TOKEN="c", ACCESS_TOKEN_SECRET="d"))
    @patch("app.check_for_updates")
    @patch("app.x_session")
    def test_wrong_account(self, session, check):
        session.return_value.get.return_value.json.return_value = {"data":{"username":"wrong"}}
        with self.assertRaises(RuntimeError):
            scheduled.monitor(Mock())
        check.assert_not_called()
