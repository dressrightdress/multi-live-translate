"""Reuse Google OAuth without copying credentials into the project."""

import asyncio
import json
import os
from datetime import datetime, timezone
from pathlib import Path
import shutil
import subprocess

import google.auth
from google.auth.exceptions import DefaultCredentialsError
from google.auth.transport.requests import Request
from google.genai import errors
from google.oauth2.credentials import Credentials

SCOPES = ["https://www.googleapis.com/auth/cloud-platform"]


def _gcloud_path():
    executable = shutil.which("gcloud")
    if executable:
        return executable
    bundled = Path.home() / "google-cloud-sdk/bin/gcloud"
    return str(bundled) if bundled.is_file() else None


def _run_gcloud(*args):
    executable = _gcloud_path()
    if not executable:
        raise RuntimeError(
            "Google Cloud CLI를 설치하고 "
            "`gcloud auth application-default login`을 실행하세요."
        )
    try:
        result = subprocess.run(
            [executable, *args], capture_output=True, text=True, timeout=30,
            check=True, env=dict(os.environ, CLOUDSDK_CORE_DISABLE_FILE_LOGGING="1",
                                 CLOUDSDK_CORE_LOG_HTTP="false"),
        )
    except (OSError, subprocess.SubprocessError):
        # Captured output contains tokens. Never include it in exceptions/logs.
        raise RuntimeError(
            "기존 Google OAuth 로그인을 불러오지 못했습니다. "
            "`gcloud auth login`으로 다시 로그인하세요."
        ) from None
    return result.stdout.strip()


def _gcloud_config(account=None, *, force_refresh=False):
    args = ["config", "config-helper", "--format=json", "--quiet"]
    # google-auth refreshes several minutes before expiry. Do not return a
    # gcloud-cached token that its refresh handler already considers expired.
    args.append("--force-auth-refresh" if force_refresh else "--min-expiry=5m")
    if account:
        args.append(f"--account={account}")
    try:
        return json.loads(_run_gcloud(*args))
    except json.JSONDecodeError:
        raise RuntimeError("Google Cloud 로그인 응답을 읽지 못했습니다.") from None


def _token_and_expiry(config):
    try:
        credential = config["credential"]
        token = credential["access_token"]
        expiry = datetime.fromisoformat(
            credential["token_expiry"].replace("Z", "+00:00")
        ).astimezone(timezone.utc).replace(tzinfo=None)
        if not token:
            raise ValueError
    except (KeyError, TypeError, ValueError):
        raise RuntimeError("Google OAuth 토큰을 가져오지 못했습니다.") from None
    return token, expiry


def load_google_auth(project=None, account=None):
    """Return (credentials, project, source), preferring ADC over gcloud OAuth."""
    project = project or os.getenv("GOOGLE_CLOUD_PROJECT") or os.getenv("GCLOUD_PROJECT")
    if project:
        project = project.strip() or None
    account = account or os.getenv("GOOGLE_OAUTH_ACCOUNT", "").strip() or None
    try:
        if account:
            # An explicitly selected account must use its own existing CLI
            # login, even when ADC belongs to another account.
            raise DefaultCredentialsError()
        credentials, adc_project = google.auth.default(scopes=SCOPES)
    except DefaultCredentialsError:
        if not account and os.getenv("GOOGLE_APPLICATION_CREDENTIALS"):
            raise RuntimeError(
                "GOOGLE_APPLICATION_CREDENTIALS의 인증 파일을 확인하세요."
            ) from None
        config = _gcloud_config(account)
        core = config.get("configuration", {}).get("properties", {}).get("core", {})
        account = account or core.get("account")
        project = project or core.get("project")

        def refresh_handler(request, scopes=None):
            return _token_and_expiry(_gcloud_config(account, force_refresh=True))

        token, expiry = _token_and_expiry(config)
        credentials = Credentials(
            token=token, expiry=expiry, scopes=SCOPES,
            refresh_handler=refresh_handler,
        )
        source = "기존 gcloud Google OAuth 로그인"
    else:
        project = project or adc_project or getattr(credentials, "quota_project_id", None)
        if not project and _gcloud_path():
            project = _run_gcloud("config", "get-value", "project")
            if project == "(unset)":
                project = None
        source = "Google Application Default Credentials"

    if not project:
        raise RuntimeError(
            "Google Cloud 프로젝트가 없습니다. .env에 GOOGLE_CLOUD_PROJECT를 "
            "설정하거나 `gcloud config set project 프로젝트ID`를 실행하세요."
        )
    quota_project = os.getenv("GOOGLE_CLOUD_QUOTA_PROJECT") or project
    if hasattr(credentials, "with_quota_project"):
        # Some google-auth versions drop both fields when cloning Credentials.
        # Without expiry the SDK treats the initial access token as perpetual.
        refresh_handler = getattr(credentials, "refresh_handler", None)
        expiry = credentials.expiry
        credentials = credentials.with_quota_project(quota_project)
        credentials.expiry = expiry
        if refresh_handler is not None:
            credentials.refresh_handler = refresh_handler
    return credentials, project, source


class OAuthRefresher:
    """Share one forced credential refresh among requests rejected together."""

    def __init__(self, credentials):
        self.credentials = credentials
        self.generation = 0
        self._lock = asyncio.Lock()
        self._refresh_task = None

    async def _refresh_once(self):
        await asyncio.to_thread(self.credentials.refresh, Request())
        self.generation += 1

    @staticmethod
    def _consume_background_exception(task):
        # A cancelled caller must not cancel the shared refresh. Retrieve an
        # eventual error even if no remaining caller is waiting for its result.
        if not task.cancelled():
            task.exception()

    async def refresh_if_needed(self, seen_generation):
        async with self._lock:
            if self.generation != seen_generation:
                return self.generation
            if self._refresh_task is None or self._refresh_task.done():
                self._refresh_task = asyncio.create_task(self._refresh_once())
                self._refresh_task.add_done_callback(self._consume_background_exception)
            refresh_task = self._refresh_task
        # Keep refresh shared if, for example, a meeting request is superseded
        # and cancelled while the blocking CLI is still issuing a new token.
        await asyncio.shield(refresh_task)
        return self.generation


async def generate_content_with_refresh(client, auth_refresher=None, **kwargs):
    """Retry the same generation once after a shared OAuth refresh on HTTP 401."""
    generation = auth_refresher.generation if auth_refresher is not None else None
    try:
        return await client.aio.models.generate_content(**kwargs)
    except errors.ClientError as exc:
        if exc.code != 401 or auth_refresher is None:
            raise
    await auth_refresher.refresh_if_needed(generation)
    return await client.aio.models.generate_content(**kwargs)
