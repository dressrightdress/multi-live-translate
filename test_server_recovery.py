import asyncio
import json
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from google.genai import errors
import websockets

import translator
from ws_server import SubtitleBroadcaster


class RunningServerRecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_failed_translation_keeps_authenticated_controls_connected(self):
        for code in (401, 403):
            with self.subTest(code=code):
                started = asyncio.Event()

                class Server(SubtitleBroadcaster):
                    async def start(self):
                        await super().start()
                        started.set()

                server = Server(port=0, token="test-recovery")
                generate = AsyncMock(side_effect=errors.ClientError(code, {
                    "error": {"code": code, "message": "PRIVATE_FAILURE_DETAILS"},
                }))
                client = SimpleNamespace(aio=SimpleNamespace(
                    models=SimpleNamespace(generate_content=generate),
                    aclose=AsyncMock(),
                ))
                args = SimpleNamespace(
                    translation_model="test", check_auth=False,
                    meeting_model="test", meeting=False, reply_language="auto",
                    meeting_context="", transcript_only=False,
                )

                async def source(client, capture, broadcaster, args,
                                 translation=None, meeting=None, auth_refresher=None):
                    await translation.submit("A sample question.")
                    await asyncio.Future()

                with patch.object(translator, "ensure_extension_token", return_value="test-recovery"), \
                        patch.object(translator, "SubtitleBroadcaster", side_effect=lambda **kwargs: server), \
                        patch.object(translator, "run_transcription", side_effect=source):
                    task = asyncio.create_task(translator.async_main(client, None, args))
                    try:
                        await asyncio.wait_for(started.wait(), 1)
                        port = server._server.sockets[0].getsockname()[1]
                        async with websockets.connect(f"ws://127.0.0.1:{port}") as browser:
                            await browser.send(json.dumps({"action": "hello", "token": "test-recovery"}))
                            initial = [json.loads(await asyncio.wait_for(browser.recv(), 1)) for _ in range(3)]
                            self.assertEqual(initial[0]["status"], "connected")
                            await browser.send(json.dumps({
                                "action": "meeting_settings", "enabled": False,
                                "reply_language": "ko", "context": "회의 설정은 계속 바꿀 수 있음",
                            }))
                            async with asyncio.timeout(1):
                                while True:
                                    message = json.loads(await browser.recv())
                                    self.assertNotIn("PRIVATE_FAILURE_DETAILS", json.dumps(message))
                                    if message.get("type") == "meeting" and message.get("reply_language") == "ko":
                                        break
                            self.assertFalse(task.done())
                            self.assertGreaterEqual(generate.await_count, 1)
                    finally:
                        task.cancel()
                        await asyncio.gather(task, return_exceptions=True)
                client.aio.aclose.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
