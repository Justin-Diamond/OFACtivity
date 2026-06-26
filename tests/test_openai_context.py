import json
import unittest
from types import SimpleNamespace
from unittest.mock import call, patch

import app


class OpenAIContextTests(unittest.TestCase):
    def test_context_uses_openai_account_and_web_search(self):
        tweet = (
            "Arctic LNG 2: Russian LNG project operator tied to Novatek's "
            "flagship LNG expansion. Sanctioned under Russia-related authorities."
        )
        response = SimpleNamespace(
            output_text=json.dumps(
                {
                    "importance": "important",
                    "reason": "Major Russian energy project.",
                    "tweet": tweet,
                }
            )
        )

        with patch.object(app, "OPENAI_API_KEY", "sk-test"), patch.object(app, "OpenAI") as openai_cls:
            client = openai_cls.return_value
            client.responses.create.return_value = response

            result = app.get_sanctions_context_with_openai("Arctic LNG 2", "OFAC")

        self.assertEqual(result, tweet)
        openai_cls.assert_called_once_with(api_key="sk-test")
        _, kwargs = client.responses.create.call_args
        self.assertEqual(kwargs["model"], app.OPENAI_MODEL)
        self.assertEqual(kwargs["tools"][0]["type"], "web_search")
        self.assertEqual(kwargs["tool_choice"], "required")
        self.assertNotIn("base_url", openai_cls.call_args.kwargs)

    def test_context_skips_routine_parties(self):
        response = SimpleNamespace(
            output_text=json.dumps(
                {
                    "importance": "unimportant",
                    "reason": "No meaningful context beyond the listing.",
                    "tweet": "",
                }
            )
        )

        with patch.object(app, "OPENAI_API_KEY", "sk-test"), patch.object(app, "OpenAI") as openai_cls:
            openai_cls.return_value.responses.create.return_value = response

            result = app.get_sanctions_context_with_openai("Small Trading LLC", "OFAC")

        self.assertIsNone(result)

    def test_context_includes_routine_when_a_draft_exists(self):
        tweet = "Small Trading LLC: UAE trading firm added to the OFAC list; official notice links it to sanctions-evasion activity."

        result = app.parse_context_payload(
            json.dumps(
                {
                    "importance": "routine",
                    "reason": "Context was available from official sources.",
                    "tweet": tweet,
                    "source_url": "",
                }
            )
        )

        self.assertEqual(result, tweet)

    def test_context_keeps_full_draft_and_source_url_for_threading(self):
        source_url = (
            "https://home.treasury.gov/news/press-releases/"
            "russia-related-sanctions-designation-important-entity"
        )
        long_tweet = "Arctic LNG 2: " + ("major Russian LNG sanctions target " * 8)

        result = app.parse_context_payload(
            json.dumps(
                {
                    "importance": "important",
                    "reason": "Major Russian energy project.",
                    "tweet": long_tweet,
                    "source_url": source_url,
                }
            )
        )

        self.assertIn(source_url, result)
        self.assertGreater(len(result), 280)

    def test_check_for_updates_replies_only_when_context_is_available(self):
        previous = [{"source": "OFAC", "name": "Existing Entity"}]
        current = previous + [
            {"source": "OFAC", "name": "Arctic LNG 2"},
            {"source": "OFAC", "name": "Small Trading LLC"},
        ]
        added_context = "Arctic LNG 2: Major Russian LNG project sanctioned under Russia-related authorities."

        with patch.object(app, "get_current_list", return_value=current), patch.object(
            app, "load_previous_state", return_value=previous
        ), patch.object(app, "save_current_state") as save_state, patch.object(
            app, "send_tweet", side_effect=["main-id", "followup-id"]
        ) as send_tweet, patch.object(
            app,
            "get_sanctions_context_with_openai",
            side_effect=[added_context, None],
        ), patch.object(app.time, "sleep"):
            app.check_for_updates()

        self.assertEqual(send_tweet.call_count, 2)
        self.assertEqual(send_tweet.call_args_list[0], call("OFAC added: Arctic LNG 2, and Small Trading LLC"))
        self.assertEqual(send_tweet.call_args_list[1], call(added_context, in_reply_to_id="main-id"))
        save_state.assert_called_once_with(current)

    def test_check_for_updates_threads_long_context_instead_of_cutting_it_off(self):
        previous = [{"source": "OFAC", "name": "Existing Entity"}]
        current = previous + [{"source": "OFAC", "name": "Arctic LNG 2"}]
        long_context = (
            "Arctic LNG 2: Russian LNG project operator tied to Novatek's flagship Arctic LNG expansion. "
            "Treasury has described the project as part of Russia's efforts to expand LNG exports despite sanctions. "
            "The designation matters because it targets a major energy project, related logistics, and sanctions-evasion networks."
        )

        with patch.object(app, "get_current_list", return_value=current), patch.object(
            app, "load_previous_state", return_value=previous
        ), patch.object(app, "save_current_state"), patch.object(
            app, "send_tweet", side_effect=["main-id", "context-1", "context-2"]
        ) as send_tweet, patch.object(
            app,
            "get_sanctions_context_with_openai",
            return_value=long_context,
        ), patch.object(app.time, "sleep"):
            app.check_for_updates()

        self.assertEqual(send_tweet.call_count, 3)
        first_context = send_tweet.call_args_list[1].args[0]
        second_context = send_tweet.call_args_list[2].args[0]
        self.assertLessEqual(len(first_context), 280)
        self.assertLessEqual(len(second_context), 280)
        self.assertEqual(f"{first_context} {second_context}", long_context)
        self.assertEqual(send_tweet.call_args_list[1], call(first_context, in_reply_to_id="main-id"))
        self.assertEqual(send_tweet.call_args_list[2], call(second_context, in_reply_to_id="context-1"))


if __name__ == "__main__":
    unittest.main()
