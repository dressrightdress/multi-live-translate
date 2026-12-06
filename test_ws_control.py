import asyncio
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock

import websockets

from ws_server import SubtitleBroadcaster, ensure_extension_token


class ExtensionTokenTests(unittest.TestCase):
    def test_token_stays_stable_and_connection_script_matches(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "chrome-extension").mkdir()
            first = ensure_extension_token(root)
            second = ensure_extension_token(root)
            self.assertEqual(first, second)
            self.assertGreaterEqual(len(first), 32)
            script = (root / "chrome-extension" / "connection.js").read_text()
            self.assertIn(json.dumps(first), script)
            self.assertEqual((root / ".subtitle-token").stat().st_mode & 0o777, 0o600)


class ControlTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.server = SubtitleBroadcaster(port=0, token="test-local-extension-token")
        self.server.on_control = AsyncMock()
        await self.server.send_event({"type": "meeting", "enabled": False, "status": "idle"})
        await self.server.start()
        port = self.server._server.sockets[0].getsockname()[1]
        self.url = f"ws://127.0.0.1:{port}"

    async def asyncTearDown(self):
        await self.server.stop()

    async def test_unknown_client_cannot_receive_meeting_data_or_send_settings(self):
        async with websockets.connect(self.url) as client:
            await client.send(json.dumps({"action": "meeting_settings", "enabled": True}))
            with self.assertRaises(websockets.exceptions.ConnectionClosed):
                await asyncio.wait_for(client.recv(), 1)
        self.server.on_control.assert_not_awaited()

    async def test_authenticated_client_gets_snapshot_and_controls(self):
        await self.server.push("한국어 자막", "")
        async with websockets.connect(self.url) as client:
            await client.send(json.dumps({"action": "hello", "token": "test-local-extension-token"}))
            messages = [json.loads(await asyncio.wait_for(client.recv(), 1)) for _ in range(3)]
            self.assertEqual(messages[0], {"type": "connection", "status": "connected"})
            self.assertEqual(messages[1]["ko"], "한국어 자막")
            self.assertEqual(messages[2]["type"], "meeting")
            await client.send(json.dumps({"action": "meeting_settings", "enabled": True, "reply_language": "ko"}))
            for _ in range(20):
                if self.server.on_control.await_count:
                    break
                await asyncio.sleep(0.01)
            self.server.on_control.assert_awaited_once_with({
                "action": "meeting_settings", "enabled": True, "reply_language": "ko",
            })
            await client.send(json.dumps({"action": "unexpected_command"}))
            await asyncio.sleep(0.02)
            self.assertEqual(self.server.on_control.await_count, 1)


class BroadcastRaceTests(unittest.IsolatedAsyncioTestCase):
    async def test_client_disconnect_during_send_does_not_crash_broadcast(self):
        server = SubtitleBroadcaster(port=0)

        class LeavingSocket:
            async def send(self, message):
                server._clients.discard(self)

        socket = LeavingSocket()
        server._clients.add(socket)
        await server.send_event({"type": "meeting", "status": "idle"})
        self.assertEqual(server._clients, set())


if __name__ == "__main__":
    unittest.main()
