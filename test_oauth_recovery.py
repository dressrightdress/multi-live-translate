"""OAuth expiry and bounded recovery checks; every token here is synthetic."""

import asyncio
from datetime import datetime, timedelta
import json
import os
from types import SimpleNamespace
import threading
import unittest
from unittest.mock import AsyncMock, Mock, call, patch

from google.genai import _api_client, errors
from google.oauth2.credentials import Credentials

import oauth_auth
from oauth_auth import OAuthRefresher, generate_content_with_refresh


def fake_config(expiry, token="fake-initial-token"):
    return {
        "configuration": {"properties": {"core": {
            "account": "pinned@example.com", "project": "pinned-project",
        }}},
        "credential": {"access_token": token, "token_expiry": expiry.isoformat() + "Z"},
    }


def client_error(code):
    return errors.ClientError(code, {"error": {
        "code": code, "message": "Synthetic request rejection",
    }})


def client_with_generate(generate):
    return SimpleNamespace(aio=SimpleNamespace(models=SimpleNamespace(generate_content=generate)))


class CredentialExpiryTests(unittest.TestCase):
    def test_quota_copy_preserves_expiry_before_any_refresh(self):
        expiry = datetime.utcnow() + timedelta(minutes=10)
        with patch.dict(os.environ, {"GOOGLE_OAUTH_ACCOUNT": "pinned@example.com"}, clear=True), \
                patch.object(oauth_auth, "_gcloud_config", return_value=fake_config(expiry)):
            credentials, project, _ = oauth_auth.load_google_auth("pinned-project")
        self.assertEqual(credentials.expiry, expiry)
        self.assertEqual(credentials.quota_project_id, project)
        self.assertIsNotNone(credentials.refresh_handler)

    def test_adc_quota_copy_also_preserves_expiry_and_handler(self):
        expiry = datetime.utcnow() + timedelta(hours=1)
        handler = Mock()
        adc = Credentials(token="fake-adc-token", expiry=expiry, refresh_handler=handler)
        with patch.dict(os.environ, {}, clear=True), \
                patch.object(oauth_auth.google.auth, "default", return_value=(adc, "adc-project")), \
                patch.object(oauth_auth, "_gcloud_config") as helper:
            credentials, _, _ = oauth_auth.load_google_auth("requested-project")
        self.assertEqual(credentials.expiry, expiry)
        self.assertIs(credentials.refresh_handler, handler)
        self.assertEqual(credentials.quota_project_id, "requested-project")
        helper.assert_not_called()

    def test_helper_requests_five_minutes_of_validity_by_default(self):
        with patch.object(oauth_auth, "_run_gcloud", return_value=json.dumps({})) as run:
            oauth_auth._gcloud_config("pinned@example.com")
        args = run.call_args.args
        self.assertIn("--min-expiry=5m", args)
        self.assertIn("--account=pinned@example.com", args)
        self.assertNotIn("--force-auth-refresh", args)

    def test_force_refresh_flag_is_mutually_exclusive_with_min_expiry(self):
        with patch.object(oauth_auth, "_run_gcloud", return_value=json.dumps({})) as run:
            oauth_auth._gcloud_config("pinned@example.com", force_refresh=True)
        args = run.call_args.args
        self.assertIn("--force-auth-refresh", args)
        self.assertIn("--account=pinned@example.com", args)
        self.assertFalse(any(arg.startswith("--min-expiry") for arg in args))


class CredentialSDKRefreshTests(unittest.IsolatedAsyncioTestCase):
    async def test_sdk_refreshes_after_two_hours_using_same_pinned_account(self):
        now = datetime.utcnow()
        initial_expiry = now + timedelta(minutes=10)
        refreshed_expiry = now + timedelta(hours=3)
        with patch.dict(os.environ, {"GOOGLE_OAUTH_ACCOUNT": "pinned@example.com"}, clear=True), \
                patch.object(oauth_auth.google.auth, "default") as adc, \
                patch.object(oauth_auth, "_gcloud_config", side_effect=[
                    fake_config(initial_expiry),
                    fake_config(refreshed_expiry, "fake-refreshed-token"),
                ]) as helper:
            credentials, _, _ = oauth_auth.load_google_auth("pinned-project")
            self.assertEqual(credentials.expiry, initial_expiry)
            client = SimpleNamespace(_get_async_auth_lock=AsyncMock(return_value=asyncio.Lock()))
            with patch("google.auth._helpers.utcnow", return_value=now + timedelta(hours=2)):
                token = await _api_client.async_get_token_from_credentials(client, credentials)
            self.assertEqual(token, "fake-refreshed-token")
            self.assertEqual(credentials.expiry, refreshed_expiry)
            self.assertEqual(helper.call_args_list, [
                call("pinned@example.com"), call("pinned@example.com", force_refresh=True),
            ])
            adc.assert_not_called()


class OAuthRecoveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.credentials = SimpleNamespace(refresh=Mock())
        self.refresher = OAuthRefresher(self.credentials)
        self.request = {"model": "fake-model", "contents": "Synthetic text"}

    async def test_401_refreshes_and_retries_same_request_once(self):
        expected = object()
        generate = AsyncMock(side_effect=[client_error(401), expected])
        result = await generate_content_with_refresh(
            client_with_generate(generate), self.refresher, **self.request)
        self.assertIs(result, expected)
        self.assertEqual(generate.call_args_list, [call(**self.request), call(**self.request)])
        self.credentials.refresh.assert_called_once()
        self.assertEqual(self.refresher.generation, 1)

    async def test_success_does_not_refresh(self):
        generate = AsyncMock(return_value="success")
        result = await generate_content_with_refresh(
            client_with_generate(generate), self.refresher, **self.request)
        self.assertEqual(result, "success")
        self.credentials.refresh.assert_not_called()
        generate.assert_awaited_once_with(**self.request)

    async def test_403_does_not_refresh_or_retry(self):
        failure = client_error(403)
        generate = AsyncMock(side_effect=failure)
        with self.assertRaises(errors.ClientError) as caught:
            await generate_content_with_refresh(
                client_with_generate(generate), self.refresher, **self.request)
        self.assertIs(caught.exception, failure)
        self.credentials.refresh.assert_not_called()
        self.assertEqual(generate.await_count, 1)

    async def test_401_without_refresher_is_propagated(self):
        failure = client_error(401)
        generate = AsyncMock(side_effect=failure)
        with self.assertRaises(errors.ClientError) as caught:
            await generate_content_with_refresh(client_with_generate(generate), **self.request)
        self.assertIs(caught.exception, failure)
        self.assertEqual(generate.await_count, 1)

    async def test_persistent_401_has_only_one_retry(self):
        failure = client_error(401)
        generate = AsyncMock(side_effect=failure)
        with self.assertRaises(errors.ClientError) as caught:
            await generate_content_with_refresh(
                client_with_generate(generate), self.refresher, **self.request)
        self.assertIs(caught.exception, failure)
        self.assertEqual(generate.await_count, 2)
        self.credentials.refresh.assert_called_once()
        self.assertEqual(self.refresher.generation, 1)

    async def test_refresh_failure_is_propagated_without_retry(self):
        failure = RuntimeError("Synthetic safe refresh error")
        self.credentials.refresh.side_effect = failure
        generate = AsyncMock(side_effect=client_error(401))
        with self.assertRaises(RuntimeError) as caught:
            await generate_content_with_refresh(
                client_with_generate(generate), self.refresher, **self.request)
        self.assertIs(caught.exception, failure)
        self.assertEqual(generate.await_count, 1)
        self.assertEqual(self.refresher.generation, 0)

    async def test_non_auth_exception_is_not_retried(self):
        failure = OSError("Synthetic network failure")
        generate = AsyncMock(side_effect=failure)
        with self.assertRaises(OSError) as caught:
            await generate_content_with_refresh(
                client_with_generate(generate), self.refresher, **self.request)
        self.assertIs(caught.exception, failure)
        self.assertEqual(generate.await_count, 1)
        self.credentials.refresh.assert_not_called()

    async def test_stale_generation_skips_another_refresh(self):
        await self.refresher.refresh_if_needed(0)
        await self.refresher.refresh_if_needed(0)
        self.credentials.refresh.assert_called_once()
        self.assertEqual(self.refresher.generation, 1)
        await self.refresher.refresh_if_needed(1)
        self.assertEqual(self.credentials.refresh.call_count, 2)
        self.assertEqual(self.refresher.generation, 2)

    async def test_simultaneous_401s_share_one_refresh(self):
        both_initial_calls = asyncio.Event()
        initial_calls = 0

        async def generate(**kwargs):
            nonlocal initial_calls
            initial_calls += 1
            if initial_calls <= 2:
                if initial_calls == 2:
                    both_initial_calls.set()
                await both_initial_calls.wait()
                raise client_error(401)
            return "success"

        mock_generate = AsyncMock(side_effect=generate)
        client = client_with_generate(mock_generate)
        results = await asyncio.gather(
            generate_content_with_refresh(client, self.refresher, **self.request),
            generate_content_with_refresh(client, self.refresher, **self.request),
        )
        self.assertEqual(results, ["success", "success"])
        self.assertEqual(mock_generate.await_count, 4)
        self.credentials.refresh.assert_called_once()
        self.assertEqual(self.refresher.generation, 1)

    async def test_request_cancellation_is_propagated(self):
        started = asyncio.Event()

        async def generate(**kwargs):
            started.set()
            await asyncio.sleep(10)

        task = asyncio.create_task(generate_content_with_refresh(
            client_with_generate(AsyncMock(side_effect=generate)), self.refresher, **self.request))
        await started.wait()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.credentials.refresh.assert_not_called()

    async def test_cancelling_one_waiter_keeps_shared_refresh_for_other_waiters(self):
        started, release = threading.Event(), threading.Event()

        def refresh(request):
            started.set()
            if not release.wait(2):
                raise RuntimeError("Synthetic refresh wait timed out")

        self.credentials.refresh.side_effect = refresh
        first = asyncio.create_task(self.refresher.refresh_if_needed(0))
        second = None
        try:
            for _ in range(100):
                if started.is_set():
                    break
                await asyncio.sleep(0.005)
            self.assertTrue(started.is_set())
            first.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await first
            second = asyncio.create_task(self.refresher.refresh_if_needed(0))
            await asyncio.sleep(0)
            release.set()
            await asyncio.wait_for(second, 1)
            self.credentials.refresh.assert_called_once()
            self.assertEqual(self.refresher.generation, 1)
        finally:
            release.set()
            if second is not None:
                await asyncio.gather(second, return_exceptions=True)


if __name__ == "__main__":
    unittest.main()
