"""Offline checks for captions, OAuth selection, reconnects, and local delivery."""

import asyncio
from datetime import datetime, timedelta
import json
import os
import subprocess
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from google.auth.exceptions import DefaultCredentialsError
from google.genai import types
import numpy as np
import websockets

from audio_capture import AudioCapture
import oauth_auth
import translator
from ws_server import SubtitleBroadcaster


class TranscriptTests(unittest.TestCase):
    def test_interim_replacement_and_final_commit(self):
        state = translator.TranscriptState()
        for text in ("今日", "今日は", "今日は晴れです"):
            state.update(types.LiveServerContent(
                interim_input_transcription=types.Transcription(text=text)), 1)
        self.assertEqual(state.text, "今日は晴れです")
        state.update(types.LiveServerContent(
            input_transcription=types.Transcription(text="今日は晴れです。")), 2)
        self.assertEqual(state.text, "今日は晴れです。")
        self.assertEqual(state.interim, "")

    def test_new_turn_replaces_previous_caption(self):
        state = translator.TranscriptState()
        state.update(types.LiveServerContent(
            input_transcription=types.Transcription(text="最初。"),
            turn_complete=True), 1)
        state.update(types.LiveServerContent(
            interim_input_transcription=types.Transcription(text="次です")), 2)
        self.assertEqual(state.text, "次です")

    def test_language_config_is_text_only(self):
        config = translator.make_config("ja-JP, ko-KR")
        self.assertEqual(config.response_modalities, [types.Modality.TEXT])
        self.assertEqual(config.input_audio_transcription.language_codes, ["ja-JP", "ko-KR"])
        self.assertEqual(translator.make_config("auto").input_audio_transcription.language_codes, [])
        self.assertIsNone(config.translation_config)
        vad = config.realtime_input_config.automatic_activity_detection
        self.assertEqual(vad.end_of_speech_sensitivity, types.EndSensitivity.END_SENSITIVITY_HIGH)
        self.assertEqual(vad.silence_duration_ms, 500)


class OAuthTests(unittest.TestCase):
    def test_existing_gcloud_login_and_refresh_are_reused(self):
        expiry = datetime.utcnow() + timedelta(hours=1)
        config = {
            "configuration": {"properties": {"core": {
                "account": "test@example.com", "project": "existing-project",
            }}},
            "credential": {"access_token": "fake-test-token", "token_expiry": expiry.isoformat() + "Z"},
        }
        with patch.dict(os.environ, {}, clear=True), \
                patch.object(oauth_auth.google.auth, "default", side_effect=DefaultCredentialsError()), \
                patch.object(oauth_auth, "_gcloud_config", return_value=config) as helper:
            credentials, project, source = oauth_auth.load_google_auth()
            self.assertEqual(project, "existing-project")
            self.assertIn("OAuth", source)
            credentials.refresh(None)
            self.assertEqual(credentials.token, "fake-test-token")
            self.assertEqual(credentials.quota_project_id, project)
            self.assertEqual(credentials.expiry, expiry)
            helper.assert_called_with("test@example.com", force_refresh=True)

    def test_adc_precedes_gcloud_and_explicit_project_wins(self):
        from google.oauth2.credentials import Credentials
        adc = Credentials(token="fake-adc")
        with patch.dict(os.environ, {}, clear=True), \
                patch.object(oauth_auth.google.auth, "default", return_value=(adc, "adc-project")), \
                patch.object(oauth_auth, "_gcloud_config") as helper:
            credentials, project, _ = oauth_auth.load_google_auth("requested-project")
            self.assertEqual(project, "requested-project")
            self.assertEqual(credentials.quota_project_id, "requested-project")
            helper.assert_not_called()

    def test_selected_learnus_account_does_not_use_other_accounts_adc(self):
        expiry = datetime.utcnow() + timedelta(hours=1)
        config = {
            "configuration": {"properties": {"core": {"project": "unrelated-default"}}},
            "credential": {"access_token": "fake-learnus-token", "token_expiry": expiry.isoformat() + "Z"},
        }
        with patch.dict(os.environ, {"GOOGLE_OAUTH_ACCOUNT": "learnus@example.com"}, clear=True), \
                patch.object(oauth_auth.google.auth, "default") as adc, \
                patch.object(oauth_auth, "_gcloud_config", return_value=config) as helper:
            credentials, project, _ = oauth_auth.load_google_auth("learnus-project")
            self.assertEqual(project, "learnus-project")
            credentials.refresh(None)
            adc.assert_not_called()
            self.assertTrue(all(call.args == ("learnus@example.com",) for call in helper.call_args_list))

    def test_invalid_explicit_credentials_do_not_switch_accounts(self):
        with patch.dict(os.environ, {"GOOGLE_APPLICATION_CREDENTIALS": "/missing.json"}, clear=True), \
                patch.object(oauth_auth.google.auth, "default", side_effect=DefaultCredentialsError()), \
                patch.object(oauth_auth, "_gcloud_config") as helper:
            with self.assertRaisesRegex(RuntimeError, "GOOGLE_APPLICATION_CREDENTIALS"):
                oauth_auth.load_google_auth()
            helper.assert_not_called()

    def test_cli_failure_does_not_expose_captured_tokens(self):
        failure = subprocess.CalledProcessError(1, ["gcloud"], output="SECRET_TOKEN")
        with patch.object(oauth_auth, "_gcloud_path", return_value="gcloud"), \
                patch.object(oauth_auth.subprocess, "run", side_effect=failure):
            with self.assertRaises(RuntimeError) as raised:
                oauth_auth._run_gcloud("config", "config-helper")
            self.assertNotIn("SECRET_TOKEN", str(raised.exception))


class CaptureTests(unittest.TestCase):
    def test_reconnect_buffer_is_bounded_and_drops_old_audio(self):
        with patch("audio_capture.sd.query_devices", return_value={
            "default_samplerate": 16000, "max_input_channels": 1,
        }):
            capture = AudioCapture(1)
        for index in range(50):
            capture._callback(np.full((1600, 1), index / 100, dtype=np.float32), 1600, None, None)
        self.assertEqual(capture._chunk_queue.qsize(), 30)
        first = np.frombuffer(capture.get_pcm16_chunk(), dtype=np.int16)
        self.assertEqual(first[0], int(0.2 * 32767))
        capture.discard_pending()
        self.assertIsNone(capture.get_pcm16_chunk(timeout=0))


class StreamingTests(unittest.IsolatedAsyncioTestCase):
    async def test_existing_extension_receives_transcript(self):
        broadcaster = SubtitleBroadcaster(port=0)
        await broadcaster.start()
        port = broadcaster._server.sockets[0].getsockname()[1]
        try:
            async with websockets.connect(f"ws://127.0.0.1:{port}") as client:
                await broadcaster.push_transcript("日本語の字幕", is_final=False)
                payload = json.loads(await asyncio.wait_for(client.recv(), timeout=1))
                self.assertEqual(payload["text"], "日本語の字幕")
                self.assertEqual(payload["ko"], payload["text"])
                self.assertEqual(payload["jp"], "")
                self.assertFalse(payload["is_final"])
                await broadcaster.push_transcript("")
                cleared = json.loads(await asyncio.wait_for(client.recv(), timeout=1))
                self.assertEqual(cleared["ko"], "")
        finally:
            await broadcaster.stop()

    async def test_multiple_turns_share_connection_and_tasks_stop(self):
        calls, delivered = [], []
        class Session:
            async def send_realtime_input(self, **kwargs):
                await asyncio.sleep(0)

            async def receive(self):
                calls.append(True)
                if len(calls) <= 2:
                    text = "一つ目。" if len(calls) == 1 else "二つ目。"
                    yield types.LiveServerMessage(server_content=types.LiveServerContent(
                        input_transcription=types.Transcription(text=text), turn_complete=True))
                else:
                    await asyncio.sleep(10)

        class Broadcaster:
            async def push_transcript(self, text, **kwargs):
                delivered.append(text)

        capture = SimpleNamespace(get_pcm16_chunk=lambda timeout: bytes(3200))
        with patch.object(translator, "SESSION_SECONDS", 0.1):
            await asyncio.wait_for(translator.run_connected_session(
                Session(), capture, Broadcaster()), timeout=1)
        self.assertEqual(delivered, ["一つ目。", "二つ目。"])
        self.assertGreaterEqual(len(calls), 2)


if __name__ == "__main__":
    unittest.main()
