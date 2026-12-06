import asyncio
import json
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from google.genai import types

import text_translation
from text_translation import KoreanSubtitlePipeline, KoreanTextTranslator
import translator


class TextTranslationTests(unittest.IsolatedAsyncioTestCase):
    async def test_translation_uses_only_text_and_passes_separate_context(self):
        response = types.GenerateContentResponse(candidates=[types.Candidate(
            finish_reason=types.FinishReason.STOP,
            content=types.Content(parts=[types.Part(text="오늘은 날씨가 좋네요.")]),
        )])
        generate = AsyncMock(return_value=response)
        client = SimpleNamespace(aio=SimpleNamespace(models=SimpleNamespace(generate_content=generate)))
        result = await KoreanTextTranslator(client).translate("今日はいい天気ですね。", "こんにちは。")
        self.assertEqual(result, "오늘은 날씨가 좋네요.")
        request = generate.call_args.kwargs
        self.assertEqual(json.loads(request["contents"]), {
            "source": "今日はいい天気ですね。", "previous_source": "こんにちは。",
        })
        self.assertIn("한국어", request["config"].system_instruction)

    async def test_incomplete_translation_is_rejected(self):
        response = types.GenerateContentResponse(candidates=[types.Candidate(
            finish_reason=types.FinishReason.MAX_TOKENS,
            content=types.Content(parts=[types.Part(text="잘린 번역")]),
        )])
        generate = AsyncMock(return_value=response)
        client = SimpleNamespace(aio=SimpleNamespace(models=SimpleNamespace(generate_content=generate)))
        with self.assertRaisesRegex(RuntimeError, "완료되지"):
            await KoreanTextTranslator(client).translate("原文")

    async def test_order_is_preserved_and_caption_expires_after_display(self):
        first_started, release_first, second_displayed = asyncio.Event(), asyncio.Event(), asyncio.Event()
        inputs, displayed = [], []

        class TextTranslator:
            async def translate(self, source, previous_source):
                inputs.append((source, previous_source))
                if source == "一つ目。":
                    first_started.set()
                    await release_first.wait()
                    return "첫 번째."
                return "두 번째."

        class Broadcaster:
            async def push(self, korean, original):
                displayed.append((korean, original))
                if korean == "두 번째.":
                    second_displayed.set()

        pipeline = KoreanSubtitlePipeline(TextTranslator(), Broadcaster())
        task = asyncio.create_task(pipeline.run())
        try:
            await pipeline.submit("一つ目。")
            await asyncio.wait_for(first_started.wait(), 1)
            await pipeline.submit("二つ目。")
            self.assertEqual(displayed, [])
            release_first.set()
            await asyncio.wait_for(second_displayed.wait(), 1)
            self.assertEqual(displayed, [("첫 번째.", ""), ("두 번째.", "")])
            self.assertIn("一つ目。", inputs[1][1])
            self.assertTrue(pipeline.has_caption)
            with patch.object(text_translation, "SUBTITLE_IDLE_SECONDS", 0.01):
                await asyncio.sleep(0.3)
            self.assertEqual(displayed[-1], ("", ""))
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def test_backlog_is_combined_without_losing_source_text(self):
        displayed = asyncio.Event()
        fake_translator = SimpleNamespace(translate=AsyncMock(return_value="첫째. 둘째."))
        broadcaster = SimpleNamespace(push=AsyncMock(side_effect=lambda *args: displayed.set()))
        pipeline = KoreanSubtitlePipeline(fake_translator, broadcaster, show_original=True)
        await pipeline.submit("一つ目。")
        await pipeline.submit("二つ目。")
        task = asyncio.create_task(pipeline.run())
        try:
            await asyncio.wait_for(displayed.wait(), 1)
            self.assertEqual(fake_translator.translate.call_args.args[0], "一つ目。\n二つ目。")
            broadcaster.push.assert_awaited_with("첫째. 둘째.", "一つ目。\n二つ目。")
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def test_interim_source_does_not_leak_into_korean_caption_line(self):
        class Session:
            def __init__(self):
                self.sent_turn = False

            async def send_realtime_input(self, **kwargs):
                await asyncio.sleep(0.01)

            async def receive(self):
                if not self.sent_turn:
                    self.sent_turn = True
                    yield types.LiveServerMessage(server_content=types.LiveServerContent(
                        interim_input_transcription=types.Transcription(text="今日は")))
                    yield types.LiveServerMessage(server_content=types.LiveServerContent(
                        input_transcription=types.Transcription(text="今日は晴れです。"),
                        turn_complete=True))
                else:
                    await asyncio.sleep(10)

        capture = SimpleNamespace(get_pcm16_chunk=lambda timeout: bytes(3200))
        broadcaster = SimpleNamespace(push_transcript=AsyncMock())
        pipeline = SimpleNamespace(submit=AsyncMock())
        meeting = SimpleNamespace(submit=AsyncMock())
        with patch.object(translator, "SESSION_SECONDS", 0.05), patch("builtins.print"):
            await asyncio.wait_for(translator.run_connected_session(
                Session(), capture, broadcaster, pipeline, meeting), 1)
        pipeline.submit.assert_awaited_once_with("今日は晴れです。")
        meeting.submit.assert_awaited_once_with("今日は晴れです。")
        broadcaster.push_transcript.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
