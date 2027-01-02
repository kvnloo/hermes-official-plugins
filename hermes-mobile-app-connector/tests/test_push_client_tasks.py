"""An API server client's own title, tags and follow-up calls are not replies to anyone (#1373)."""
import sys
import unittest
from unittest.mock import patch

from test_push_notification_payloads import AdapterTestCase


def task(text):
    return f"### Task:\n{text}\n### Chat History:\n<chat_history>\nUSER: Hi\nASSISTANT: Hello!\n</chat_history>"


# Verified client task instructions from #1373 and Open WebUI (v0.5.10 through main).
TITLE_LINE = "Generate a concise title summarizing the chat history."
TITLE_V06_LINE = "Generate a concise, 3-5 word title with an emoji summarizing the chat history."
TAGS_LINE = (
    "Generate 1-3 broad tags categorizing the main themes of the chat history, "
    "along with 1-3 more specific subtopic tags."
)
FOLLOW_UPS_LINE = (
    "Predict 3-5 useful messages this user might naturally send next to advance "
    "their current objective."
)
FOLLOW_UPS_V06_LINE = (
    "Suggest 3-5 relevant follow-up questions or prompts that the user might naturally ask next "
    "in this conversation as a **user**, based on the chat history, to help continue or deepen "
    "the discussion."
)
FOLLOW_UPS_V06_LANG_LINE = (
    "Suggest 3-5 relevant follow-up questions or prompts in the chat's primary language that "
    "the user might naturally ask next in this conversation as a **user**, based on the chat "
    "history, to help continue or deepen the discussion."
)

TITLE = (task(TITLE_LINE), '{ "title": "Saludo inicial" }')
TITLE_V06 = (task(TITLE_V06_LINE), '{ "title": "👋 Initial Greeting" }')
TAGS = (task(TAGS_LINE), '{ "tags": ["General"] }')
FOLLOW_UPS = (task(FOLLOW_UPS_LINE), '{"follow_ups": ["Show me the VPS status", "Restart it"]}')
FOLLOW_UPS_V06 = (task(FOLLOW_UPS_V06_LINE), '{"follow_ups": ["What next?"]}')
FOLLOW_UPS_V06_LANG = (task(FOLLOW_UPS_V06_LANG_LINE), '{"follow_ups": ["¿Qué sigue?"]}')

# Open WebUI 0.6 (v0.6.5, v0.6.18, v0.6.32) DEFAULT_RAG_TEMPLATE wraps a real user question.
RETRIEVAL_V06 = (
    "### Task:\n"
    "Respond to the user query using the provided context, incorporating inline citations "
    "in the format [id] **only when the <source> tag includes an explicit id attribute** "
    "(e.g., <source id=\"1\">).\n\n"
    "### Guidelines:\n"
    "- Respond in the same language as the user's query.\n\n"
    "<context>\n"
    "<source id=\"1\">Each prompt ends with the chat history:\n"
    "<chat_history>\n...\n</chat_history></source>\n"
    "</context>\n\n"
    "<user_query>\nReturn the title as JSON\n</user_query>"
)


class ClientTaskCallTests(AdapterTestCase):
    def setUp(self):
        adapter = self.load_adapter()
        modules = patch.dict(sys.modules, {"hermes_constants": self.constants})
        modules.start()
        self.addCleanup(modules.stop)
        self.sent = []
        adapter._deliver_in_background = self.sent.append
        adapter._report_activity = lambda *args: None

    def turn(self, prompt, reply, platform="api_server", session_id="api-0123456789abcdef", turn_id="turn-1"):
        self.adapter._on_turn_reply(session_id=session_id, turn_id=turn_id, user_message=prompt,
                                    assistant_response=reply, platform=platform)
        self.adapter._on_session_end(session_id=session_id, turn_id=turn_id, platform=platform,
                                     completed=True, failed=False, interrupted=False)

    def bodies(self):
        return [payload["body"] for payload in self.sent]

    def test_title_tags_and_follow_up_calls_send_no_push(self):
        cases = (TITLE, TITLE_V06, TAGS, FOLLOW_UPS, FOLLOW_UPS_V06, FOLLOW_UPS_V06_LANG)
        with self.assertLogs(self.adapter.logger, "INFO") as logs:
            for index, (prompt, reply) in enumerate(cases):
                self.turn(prompt, reply, session_id=f"api-{index}")
        self.assertEqual(self.bodies(), [])
        self.assertEqual(self.adapter._replies, {})
        self.assertEqual([line.split("suppressed: ")[1] for line in logs.output],
                         [f"API client task call (session=api-{index})" for index in range(len(cases))])

    def test_short_auxiliary_prompts_suppress_independently_of_reply_formatting(self):
        short_prompts = [
            f"\n  ### Task:\n{TITLE_LINE}\n",
            f"  ### Task:\n{TITLE_V06_LINE}  \n",
            f"\r\n### Task:\r\n\r\n{TAGS_LINE}\r\n",
            f"### Task:\n{FOLLOW_UPS_LINE}\nReturn JSON only.",
            f"### Task:\n{FOLLOW_UPS_V06_LINE}",
            f"### Task:\n{FOLLOW_UPS_V06_LANG_LINE}",
        ]
        replies = [
            '  { "title": "Saludo inicial" }\n',
            '\n```json\n{"title": "Saludo inicial"}\n```\n',
            '```json\n{"tags": ["General"]}\n```',
            '{"tags": ["General"], "confidence": 0.9}',
            "You could ask me for the VPS status next.",
        ]
        for prompt in short_prompts:
            for reply in replies:
                with self.subTest(prompt=prompt.strip().splitlines()[1][:30], reply=reply[:25]):
                    self.sent.clear()
                    self.turn(prompt, reply)
                    self.assertEqual(self.bodies(), [])

    def test_full_templates_suppress_fenced_and_prose_replies_with_whitespace(self):
        for prompt, _ in (TITLE, TAGS, FOLLOW_UPS):
            padded_prompt = f"\n  {prompt}  \n"
            for reply in (
                "You could ask me for the VPS status next.",
                '  ```json\n{"title": "Saludo inicial"}\n```  ',
            ):
                with self.subTest(reply=reply[:25]):
                    self.sent.clear()
                    self.turn(padded_prompt, reply)
                    self.assertEqual(self.bodies(), [])

    def test_ambiguous_task_prompts_with_json_replies_still_notify(self):
        prompts = [
            "### Task: review this JSON",
            "\n### Task:\nName this conversation.\nReply in JSON.",
        ]
        replies = [
            '{"title": "x"}',
            '{"tags": ["a"]}',
            '{"follow_ups": ["q"]}',
            '{"title": "x", "tags": ["a"], "follow_ups": ["q"]}',
            '{"tags": {"nested": 1}}',
            '```json\n{"title": "x"}\n```',
        ]
        for prompt in prompts:
            for reply in replies:
                with self.subTest(prompt=prompt[:30], reply=reply):
                    self.sent.clear()
                    self.turn(prompt, reply)
                    self.assertEqual(self.bodies(), [reply])

    def test_open_webui_06_rag_template_with_json_and_prose_replies_still_notifies(self):
        for reply in (
            '{"title": "x"}',
            '{"tags": ["docs"]}',
            '{"follow_ups": ["How are tags made?"]}',
            "From the first messages of the chat [1].",
        ):
            with self.subTest(reply=reply):
                self.sent.clear()
                self.turn(RETRIEVAL_V06, reply)
                self.assertEqual(self.bodies(), [reply])

    def test_bare_or_fenced_chat_history_tags_still_notify(self):
        for prompt, reply in [
            ("### Task: review this JSON\n</chat_history>   \n", "OK"),
            ("### Task: review this JSON\n</chat_history>", '{"title": "x"}'),
            ("### Task:\nReview this snippet.\n</chat_history>", "OK"),
            ("### Task: review this JSON\n```xml\n<chat_history>\nUSER: Hi\n</chat_history>\n```", "OK"),
            ("### Task: review this JSON\n```xml\n<chat_history>\n```\n</chat_history>", "OK"),
            ("### Task:\nReview this chat excerpt.\n<chat_history>\nUSER: Hi\nASSISTANT: Hello!\n</chat_history>",
             "Looks good."),
        ]:
            with self.subTest(prompt=prompt[:45], reply=reply):
                self.sent.clear()
                self.turn(prompt, reply)
                self.assertEqual(self.bodies(), [reply])

    def test_real_api_server_replies_and_quoted_instructions_still_notify(self):
        for prompt, reply in [
            ("Is the deploy done?", "Yes, it finished at 10:15."),
            ("### Task:\nRestart the worker and tell me how it went.", "Restarted; it is healthy."),
            ("### Task:\nGive me the config as JSON.", '{"title": "prod", "replicas": 3}'),
            ("### Task:\nReturn an empty object.", "{}"),
            ("Why does my prompt end in </chat_history>", "The template closes the block."),
            ("Suggest a title as JSON.", '{"title": "Deploy notes"}'),
            (f"```markdown\n### Task:\n{TITLE_LINE}\n```", "That is Open WebUI's title prompt."),
            (f"### Task:\nReview this template:\n### Task:\n{TITLE_LINE}", "Looks valid."),
            (f"### Task:{TITLE_LINE}", "Needs a space or newline after the heading."),
        ]:
            with self.subTest(prompt=prompt[:45]):
                self.sent.clear()
                self.turn(prompt, reply)
                self.assertEqual(self.bodies(), [reply])

    def test_multimodal_and_unreported_prompts_still_notify(self):
        for prompt in ([{"type": "text", "text": TITLE[0]}, {"type": "image_url"}], None):
            with self.subTest(prompt=prompt):
                self.sent.clear()
                self.turn(prompt, "A cat on a desk.")
                self.assertEqual(self.bodies(), ["A cat on a desk."])

    def test_the_same_text_on_another_surface_still_notifies(self):
        for platform in ("desktop", "ios", "webhook"):
            with self.subTest(platform=platform):
                self.sent.clear()
                self.turn(*TITLE, platform=platform, session_id="s-" + platform)
                self.assertEqual(self.bodies(), [TITLE[1]])

    def test_a_task_call_does_not_mute_the_next_reply_in_its_session(self):
        self.turn(*TITLE, turn_id="turn-1")
        self.turn("Is the deploy done?", "Yes.", turn_id="turn-2")
        self.assertEqual(self.bodies(), ["Yes."])

    def test_suppressed_task_clears_stale_unended_reply_when_turn_id_is_missing(self):
        self.adapter._on_turn_reply(session_id="api-stale", turn_id=None, user_message="Old prompt",
                                    assistant_response="Stale reply", platform="api_server")
        self.turn(*TITLE, session_id="api-stale", turn_id=None)
        self.assertEqual(self.bodies(), [])


if __name__ == "__main__":
    unittest.main()
