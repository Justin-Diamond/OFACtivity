import unittest
from unittest.mock import Mock, patch

import app


def row(name, source="OFAC"):
    return dict(name=name, source=source)


class DeliveryTests(unittest.TestCase):
    def setUp(self):
        self.state = {}
        store = Mock()
        store.get.side_effect = self.state.get
        store.set.side_effect = self.state.__setitem__
        store.delete.side_effect = self.state.pop
        self.store = store
        self.enterContext(patch.object(app, "redis_client", store))
        self.send = self.enterContext(patch.object(app, "send_tweet", return_value="1"))
        self.feed = self.enterContext(patch.object(app, "get_current_list"))
        self.enterContext(patch.object(app, "get_sanctions_context_with_openai", return_value=None))
        self.feed.return_value = [row("Existing")]
        app.check_for_updates(store)
        self.send.assert_not_called()

    def test_rejected_post_does_not_advance_state(self):
        self.feed.return_value += [row("New")]
        self.send.side_effect = RuntimeError("403")
        with self.assertRaises(RuntimeError):
            app.check_for_updates(self.store)
        self.assertEqual(app.load_previous_state(), [row("Existing")])
        self.assertIn(app.PENDING, self.state)

    def test_resume_after_partial_thread(self):
        self.feed.return_value += [row("A" * 200), row("B" * 200)]
        self.send.side_effect = ["root", RuntimeError("429"), "reply"]
        with self.assertRaises(RuntimeError):
            app.check_for_updates(self.store)
        failed = self.send.call_args
        app.check_for_updates(self.store)
        self.assertEqual(self.send.call_args, failed)
        self.assertEqual(failed.kwargs["in_reply_to_id"], "root")
        self.assertEqual(self.send.call_count, 3)
        self.assertNotIn(app.PENDING, self.state)
        self.assertEqual(app.load_previous_state(), self.feed.return_value)

    def test_backlog(self):
        self.feed.return_value += [row(str(i) * 100) for i in range(30)]
        app.check_for_updates(self.store)
        app.check_for_updates(self.store)
        self.send.assert_called_once()
        self.assertIn("30 additions", self.send.call_args.args[0])

    def test_source_change(self):
        added, removed = app.compare_lists([row("ABC")], [row("ABC", "BIS")])
        self.assertEqual(added, {"BIS": ["ABC"]})
        self.assertEqual(removed, {"OFAC": ["ABC"]})


class FeedTests(unittest.TestCase):
    @patch("app.requests.get")
    def test_incomplete_feed(self, get):
        get.return_value.json.return_value = dict(results=[row("A")], total=2)
        with self.assertRaises(ValueError):
            app.get_current_list()
