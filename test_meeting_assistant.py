import asyncio
from copy import deepcopy
import json
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from google.genai import types

import meeting_assistant
from meeting_assistant import MeetingAssistant, MeetingSuggestion, _reply_language_instruction, _validated_suggestion


def suggestion(tag=""):
    return {
        "question": "일정에 대한 의견을 묻고 있습니다." + tag,
        "summary": "일정과 가능한 다음 단계를 확인할 필요가 있습니다.",
        "options": [
            {"label": "짧게 답하기", "reply": "Let me check the schedule." + tag,
             "meaning_ko": "일정을 확인해 보겠습니다."},
            {"label": "설명 덧붙이기", "reply": "I will review the scope before confirming." + tag,
             "meaning_ko": "확답하기 전에 범위를 검토하겠습니다."},
            {"label": "확인 질문", "reply": "Which part has the highest priority?" + tag,
             "meaning_ko": "어느 부분이 가장 우선인가요?"},
        ],
    }


def response(value=None, reason=types.FinishReason.STOP):
    return types.GenerateContentResponse(candidates=[types.Candidate(
        finish_reason=reason,
        content=types.Content(parts=[types.Part(text=json.dumps(
            suggestion() if value is None else value, ensure_ascii=False))]),
    )])


class Broadcaster:
    def __init__(self):
        self.events = []

    async def send_event(self, payload):
        self.events.append(deepcopy(payload))


async def eventually(predicate, timeout=1):
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0.001)


class ValidationTests(unittest.TestCase):
    def test_language_hint_follows_latest_utterance_and_explicit_korean_setting(self):
        self.assertIn("in Japanese", _reply_language_instruction("이전 한국어 발화\n金曜日までに納品できますか。", "auto"))
        self.assertIn("in Korean", _reply_language_instruction("以前の日本語です\n일정을 확인해 주시겠어요?", "auto"))
        self.assertIn("in Korean", _reply_language_instruction("金曜日までに納品できますか。", "ko"))
        self.assertNotIn("in Japanese", _reply_language_instruction("We may say こんにちは when greeting guests. Can we review the plan?", "auto"))

    def test_three_distinct_options_are_required(self):
        self.assertEqual(len(_validated_suggestion(response())["options"]), 3)
        malformed = suggestion()
        malformed["options"] = malformed["options"][:2]
        with self.assertRaises(ValueError):
            _validated_suggestion(response(malformed))
        malformed = suggestion()
        malformed["options"][1]["reply"] = malformed["options"][0]["reply"]
        with self.assertRaises(ValueError):
            _validated_suggestion(response(malformed))

    def test_incomplete_and_empty_results_are_rejected(self):
        with self.assertRaises(ValueError):
            _validated_suggestion(response(reason=types.FinishReason.MAX_TOKENS))
        malformed = suggestion()
        malformed["summary"] = "  "
        with self.assertRaises(ValueError):
            _validated_suggestion(response(malformed))


class MeetingAssistantTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.generate = AsyncMock(return_value=response())
        self.client = SimpleNamespace(aio=SimpleNamespace(models=SimpleNamespace(
            generate_content=self.generate)))
        self.broadcaster = Broadcaster()
        self.assistant = MeetingAssistant(self.client, self.broadcaster)
        self.debounce = patch.object(meeting_assistant, "DEBOUNCE_SECONDS", 0.01)
        self.debounce.start()
        self.worker = asyncio.create_task(self.assistant.run())

    async def asyncTearDown(self):
        self.worker.cancel()
        await asyncio.gather(self.worker, return_exceptions=True)
        self.debounce.stop()

    async def enable(self, **values):
        await self.assistant.handle_control(dict(action="meeting_settings", enabled=True, **values))

    async def test_off_does_not_record_or_call_model(self):
        await self.assistant.submit("Can we meet Friday?")
        await asyncio.sleep(0.03)
        self.generate.assert_not_awaited()
        self.assertEqual(list(self.assistant._history), [])
        self.assertEqual(self.assistant.snapshot["status"], "idle")

    async def test_sources_coalesce_in_order_with_context_and_language(self):
        await self.enable(reply_language="ko", context="마감일은 아직 미정")
        await self.assistant.submit("We need a new plan.")
        await self.assistant.submit("Can we meet Friday?")
        await eventually(lambda: self.assistant.snapshot["status"] == "ready")
        self.generate.assert_awaited_once()
        request = self.generate.call_args.kwargs
        self.assertEqual(json.loads(request["contents"]), {
            "meeting_context": "마감일은 아직 미정", "reply_language": "ko",
            "transcript": "We need a new plan.\nCan we meet Friday?",
        })
        self.assertEqual(request["config"].response_schema, MeetingSuggestion)
        self.assertEqual(len(self.assistant.snapshot["options"]), 3)
        snapshot = self.assistant.snapshot
        snapshot["options"][0]["reply"] = "changed"
        self.assertNotEqual(self.assistant.snapshot["options"][0]["reply"], "changed")

    async def test_disabling_cancels_inflight_and_does_not_publish_ready(self):
        started = asyncio.Event()
        cancelled = asyncio.Event()
        async def slow(**kwargs):
            started.set()
            try:
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                cancelled.set()
                raise
        self.generate.side_effect = slow
        await self.enable()
        await self.assistant.submit("What do you think?")
        await asyncio.wait_for(started.wait(), 1)
        await self.assistant.handle_control({"action": "meeting_settings", "enabled": False})
        await asyncio.wait_for(cancelled.wait(), 1)
        self.assertFalse(self.assistant.snapshot["enabled"])
        self.assertEqual(self.assistant.snapshot["status"], "idle")
        self.assertFalse(any(event["status"] == "ready" for event in self.broadcaster.events))
        self.assertFalse(self.worker.done())

    async def test_new_source_discards_late_uncancellable_old_response(self):
        started = asyncio.Event()
        release = asyncio.Event()
        async def slow(**kwargs):
            request = json.loads(kwargs["contents"])
            if request["transcript"] == "Old question?":
                started.set()
                try:
                    await release.wait()
                except asyncio.CancelledError:
                    # A remote response may already have completed while local
                    # cancellation arrived; revision checks must still protect UI.
                    return response(suggestion("OLD"))
            return response(suggestion("NEW"))
        self.generate.side_effect = slow
        await self.enable()
        await self.assistant.submit("Old question?")
        await asyncio.wait_for(started.wait(), 1)
        await self.assistant.submit("New question?")
        await eventually(lambda: self.assistant.snapshot["status"] == "ready")
        ready = [event for event in self.broadcaster.events if event["status"] == "ready"]
        self.assertEqual(len(ready), 1)
        self.assertTrue(ready[0]["question"].endswith("NEW"))

    async def test_settings_change_discards_old_result_and_uses_new_settings(self):
        started = asyncio.Event()
        async def generate(**kwargs):
            data = json.loads(kwargs["contents"])
            if data["reply_language"] == "auto":
                started.set()
                try:
                    await asyncio.sleep(10)
                except asyncio.CancelledError:
                    return response(suggestion("OLD"))
            return response(suggestion("KO"))
        self.generate.side_effect = generate
        await self.enable()
        await self.assistant.submit("Can you confirm the schedule?")
        await asyncio.wait_for(started.wait(), 1)
        await self.assistant.handle_control({
            "action": "meeting_settings", "reply_language": "ko", "context": "확인 전에는 약속하지 않기",
        })
        await eventually(lambda: self.assistant.snapshot["status"] == "ready")
        ready = [event for event in self.broadcaster.events if event["status"] == "ready"]
        self.assertEqual(len(ready), 1)
        self.assertTrue(ready[0]["question"].endswith("KO"))
        self.assertEqual(ready[0]["reply_language"], "ko")

    async def test_clear_and_invalid_settings_are_safe(self):
        await self.enable()
        self.assertFalse(await self.assistant.handle_control({"action": "meeting_settings", "enabled": "false"}))
        self.assertFalse(await self.assistant.handle_control({"action": "unknown"}))
        await self.assistant.submit("A previous meeting.")
        await self.assistant.handle_control({"action": "meeting_clear"})
        await asyncio.sleep(0.03)
        self.generate.assert_not_awaited()
        self.assertEqual(list(self.assistant._history), [])
        self.assertEqual(self.assistant.snapshot["status"], "idle")

    async def test_model_failure_keeps_worker_available_for_next_source(self):
        self.generate.side_effect = [ValueError("bad response"), response()]
        await self.enable()
        await self.assistant.submit("First?")
        await eventually(lambda: self.assistant.snapshot["status"] == "error")
        self.assertNotIn("bad response", self.assistant.snapshot["error"])
        await self.assistant.submit("Second?")
        await eventually(lambda: self.assistant.snapshot["status"] == "ready")
        self.assertFalse(self.worker.done())

    async def test_worker_shutdown_cancels_request_without_publishing_late_ready(self):
        started = asyncio.Event()
        cancelled = asyncio.Event()
        async def slow(**kwargs):
            started.set()
            try:
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                cancelled.set()
                return response(suggestion("LATE"))
        self.generate.side_effect = slow
        await self.enable()
        await self.assistant.submit("Can you respond?")
        await asyncio.wait_for(started.wait(), 1)
        self.worker.cancel()
        await asyncio.wait_for(asyncio.gather(self.worker, return_exceptions=True), 1)
        self.assertTrue(self.worker.cancelled())
        self.assertTrue(cancelled.is_set())
        self.assertFalse(any(event["status"] == "ready" for event in self.broadcaster.events))

    async def test_disable_during_status_broadcast_prevents_starting_a_request(self):
        started, release = asyncio.Event(), asyncio.Event()
        original_send = self.broadcaster.send_event
        count = 0
        async def slow_status(payload):
            nonlocal count
            if payload["status"] == "analyzing":
                count += 1
                if count == 2:
                    started.set()
                    await release.wait()
            await original_send(payload)
        self.broadcaster.send_event = slow_status
        await self.enable()
        await self.assistant.submit("Could you confirm?")
        await asyncio.wait_for(started.wait(), 1)
        disable = asyncio.create_task(self.assistant.handle_control({
            "action": "meeting_settings", "enabled": False,
        }))
        try:
            await eventually(lambda: not self.assistant.enabled)
            release.set()
            await asyncio.wait_for(disable, 1)
            await asyncio.sleep(0.03)
            self.generate.assert_not_awaited()
        finally:
            release.set()
            if not disable.done():
                disable.cancel()
            await asyncio.gather(disable, return_exceptions=True)


if __name__ == "__main__":
    unittest.main()
