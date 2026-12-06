import asyncio
import hmac
import json
from pathlib import Path
import secrets

import websockets

PORT = 8765


def ensure_extension_token(root):
    """Keep local caption/control access restricted to this extension package."""
    root = Path(root)
    token_path = root / ".subtitle-token"
    try:
        token = token_path.read_text().strip()
    except FileNotFoundError:
        token = ""
    if not token:
        token = secrets.token_urlsafe(32)
        token_path.write_text(token + "\n")
    token_path.chmod(0o600)
    # This script runs in the extension's isolated content-script world.
    connection_path = root / "chrome-extension" / "connection.js"
    connection_path.write_text(
        "// Local extension handshake. Do not log or publish this value.\n"
        + "globalThis.TRANSLATION_SUBTITLE_TOKEN = " + json.dumps(token) + ";\n"
    )
    return token


class SubtitleBroadcaster:
    """Local WebSocket server the Chrome extension connects to for live subtitle text."""

    def __init__(self, host="127.0.0.1", port=PORT, token=None):
        self.host = host
        self.port = port
        self._clients = set()
        self._server = None
        self.token = token
        self.on_control = None
        self._last_subtitle = {"ko": "", "jp": ""}
        self._last_events = {}

    async def start(self):
        self._server = await websockets.serve(
            self._handle_client, self.host, self.port, max_size=32768
        )
        print(f"자막 WebSocket 서버 시작: ws://{self.host}:{self.port}")

    async def _handle_client(self, websocket):
        if self.token:
            try:
                hello = json.loads(await asyncio.wait_for(websocket.recv(), timeout=5))
                supplied = hello.get("token", "") if isinstance(hello, dict) else ""
                authenticated = (isinstance(hello, dict) and hello.get("action") == "hello"
                                 and isinstance(supplied, str)
                                 and hmac.compare_digest(supplied.encode(), self.token.encode()))
            except (TimeoutError, ValueError, TypeError, websockets.exceptions.ConnectionClosed):
                authenticated = False
            if not authenticated:
                await websocket.close(code=1008, reason="Extension authentication required")
                return
        self._clients.add(websocket)
        try:
            if self.token:
                await websocket.send(json.dumps({"type": "connection", "status": "connected"}))
                await websocket.send(json.dumps(self._last_subtitle, ensure_ascii=False))
                for event in tuple(self._last_events.values()):
                    await websocket.send(json.dumps(event, ensure_ascii=False))
            async for raw in websocket:
                if self.on_control is None:
                    continue
                try:
                    payload = json.loads(raw)
                except (ValueError, TypeError):
                    continue
                if not isinstance(payload, dict):
                    continue
                if payload.get("action") in ("meeting_settings", "meeting_clear"):
                    await self.on_control(payload)
        finally:
            self._clients.discard(websocket)

    async def stop(self):
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()

    async def push_transcript(self, text, is_final=True):
        # Keep `ko` as the main white line for the already installed extension.
        self._last_subtitle = {
            "mode": "transcription", "text": text, "is_final": is_final,
            "ko": text, "jp": "",
        }
        await self._broadcast(self._last_subtitle)

    async def push(self, korean_text, japanese_text=""):
        self._last_subtitle = {"ko": korean_text, "jp": japanese_text}
        await self._broadcast(self._last_subtitle)

    async def send_event(self, payload):
        if payload.get("type"):
            self._last_events[payload["type"]] = json.loads(json.dumps(payload))
        await self._broadcast(payload)

    async def _broadcast(self, payload):
        if not self._clients:
            return
        message = json.dumps(payload, ensure_ascii=False)
        stale = []
        for ws in tuple(self._clients):
            try:
                await ws.send(message)
            except websockets.exceptions.ConnectionClosed:
                stale.append(ws)
        for ws in stale:
            self._clients.discard(ws)
