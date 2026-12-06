"""Translation outages must not stop the local caption/control service."""

import asyncio
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from google.genai import errors

import text_translation
from text_translation import KoreanSubtitlePipeline


class RecordingBroadcaster:
    """Record browser-facing captions without touching a real socket/model."""

    def __init__(self):
        self.messages = []

    async def push(self, korean_text, original_text=""):
        self.messages.append((korean_text, original_text))


async def eventually(predicate, timeout=3):
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0.005)


def api_error(code, message):
    error_class = errors.ServerError if code >= 500 else errors.ClientError
    return error_class(code, {"error": {"code": code, "message": message}})


class TranslationRecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.workers = []
        self.patches = [
            patch.object(text_translation, "TRANSLATION_RETRY_DELAY_SECONDS", 0.01),
            patch.object(text_translation, "TRANSLATION_CONFIG_RETRY_SECONDS", 0.01),
            patch("builtins.print"),
        ]
        for item in self.patches:
            item.start()

    async def asyncTearDown(self):
        for worker in self.workers:
            worker.cancel()
        await asyncio.gather(*self.workers, return_exceptions=True)
        for item in reversed(self.patches):
            item.stop()

    def start_pipeline(self, translate, show_original=False):
        broadcaster = RecordingBroadcaster()
        pipeline = KoreanSubtitlePipeline(
            SimpleNamespace(translate=translate), broadcaster,
            show_original=show_original,
        )
        worker = asyncio.create_task(pipeline.run())
        self.workers.append(worker)
        return pipeline, broadcaster, worker

    async def test_transient_failure_keeps_pipeline_alive_and_next_source_succeeds(self):
        failures = (
            lambda: api_error(503, "temporary upstream outage"),
            lambda: OSError("temporary connection failure"),
        )
        for make_failure in failures:
            with self.subTest(failure_type=type(make_failure()).__name__):
                attempted = []

                async def translate(source, previous_source):
                    attempted.append(source)
                    if source == "failing utterance":
                        raise make_failure()
                    return "후속 발화의 한국어 번역"

                pipeline, broadcaster, worker = self.start_pipeline(translate)
                await pipeline.submit("failing utterance")
                await eventually(lambda: bool(broadcaster.messages) or worker.done())
                self.assertFalse(worker.done(), "A translation outage stopped the pipeline.")
                await pipeline.submit("the next utterance")
                await eventually(lambda: any(
                    korean == "후속 발화의 한국어 번역"
                    for korean, _ in broadcaster.messages
                ) or worker.done())
                self.assertFalse(worker.done())
                self.assertIn("the next utterance", attempted)
                self.assertIn(("후속 발화의 한국어 번역", ""), broadcaster.messages)
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)

    async def test_persistent_auth_or_permission_error_stays_alive_and_hides_details(self):
        secret = "PRIVATE_CREDENTIAL_SENTINEL_DO_NOT_DISPLAY"
        source = "PRIVATE_SOURCE_SENTINEL_DO_NOT_DISPLAY"
        for code in (401, 403):
            with self.subTest(status=code):
                attempted = []

                async def translate(current_source, previous_source):
                    attempted.append(current_source)
                    raise api_error(code, secret)

                pipeline, broadcaster, worker = self.start_pipeline(translate, show_original=True)
                await pipeline.submit(source)
                await eventually(lambda: bool(broadcaster.messages) or worker.done())
                self.assertFalse(worker.done(), "An auth/permission error stopped the pipeline.")
                self.assertTrue(broadcaster.messages, "The UI received no actionable failure status.")
                for korean, original in broadcaster.messages:
                    self.assertNotIn(secret, korean)
                    self.assertNotIn(secret, original)
                    self.assertNotIn(source, korean)
                    self.assertNotIn(source, original)
                    self.assertEqual(original, "")
                # A short patched cooldown should leave the worker able to
                # accept later audio rather than exiting or blocking ingestion.
                await asyncio.sleep(0.03)
                await asyncio.wait_for(pipeline.submit("later source"), 0.2)
                await eventually(lambda: any("later source" in value for value in attempted) or worker.done())
                self.assertFalse(worker.done())
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)

    async def test_full_queue_during_cooldown_does_not_block_and_keeps_latest_source(self):
        async def translate(source, previous_source):
            raise OSError("temporary outage")

        pipeline, broadcaster, worker = self.start_pipeline(translate)
        await pipeline.submit("first failure")
        await eventually(lambda: bool(broadcaster.messages) or worker.done())
        self.assertFalse(worker.done())
        # submit() must not yield waiting for queue capacity. These arrivals
        # happen while the worker is backing off from the failed request.
        sources = [f"queued utterance {index}" for index in range(25)]
        async with asyncio.timeout(0.2):
            for source in sources:
                await pipeline.submit(source)
        queued = []
        while not pipeline.pending.empty():
            queued.append(pipeline.pending.get_nowait())
        self.assertLessEqual(len(queued), pipeline.pending.maxsize)
        self.assertTrue(queued)
        self.assertEqual(queued[-1], sources[-1])
        self.assertNotIn(sources[0], queued)
        self.assertFalse(worker.done())

    async def test_cancellation_during_cooldown_stops_worker_promptly(self):
        async def translate(source, previous_source):
            raise api_error(503, "temporary outage")

        pipeline, broadcaster, worker = self.start_pipeline(translate)
        await pipeline.submit("failure before shutdown")
        await eventually(lambda: bool(broadcaster.messages) or worker.done())
        self.assertFalse(worker.done())
        worker.cancel()
        await asyncio.wait_for(asyncio.gather(worker, return_exceptions=True), 0.3)
        self.assertTrue(worker.cancelled())
        count = len(broadcaster.messages)
        await asyncio.sleep(0.03)
        self.assertEqual(len(broadcaster.messages), count)

    async def test_cancellation_also_cancels_an_inflight_translation(self):
        started, cancelled = asyncio.Event(), asyncio.Event()

        async def translate(source, previous_source):
            started.set()
            try:
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                cancelled.set()
                raise

        pipeline, broadcaster, worker = self.start_pipeline(translate)
        await pipeline.submit("request active during shutdown")
        await asyncio.wait_for(started.wait(), 1)
        worker.cancel()
        await asyncio.wait_for(asyncio.gather(worker, return_exceptions=True), 0.3)
        self.assertTrue(worker.cancelled())
        self.assertTrue(cancelled.is_set())
        self.assertEqual(broadcaster.messages, [])


if __name__ == "__main__":
    unittest.main()
