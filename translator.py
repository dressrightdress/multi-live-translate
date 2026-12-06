"""Transcribe speech with Google OAuth, then display Korean translations.

The original filename is retained for compatibility with existing launch commands.
"""

import argparse
import asyncio
from dataclasses import dataclass
import os
from pathlib import Path
import sys

import numpy as np
from dotenv import load_dotenv
from google import genai
from google.genai import errors, types
from google.auth.exceptions import GoogleAuthError
from websockets.exceptions import ConnectionClosed, InvalidHandshake

from audio_capture import AudioCapture, find_input_device, list_input_devices
from oauth_auth import OAuthRefresher, load_google_auth
from meeting_assistant import MeetingAssistant
from text_translation import KoreanSubtitlePipeline, KoreanTextTranslator
from ws_server import SubtitleBroadcaster, ensure_extension_token

load_dotenv(Path(__file__).resolve().parent / ".env")

LINE_RESET_IDLE_SECONDS = 3.0
MAX_LINE_CHARS = 100
SESSION_SECONDS = 540  # Renew before the model's 10-minute session limit.


@dataclass
class TranscriptState:
    final: str = ""
    interim: str = ""
    last_update: float = 0.0
    turn_finished: bool = False

    def update(self, content, now):
        interim = content.interim_input_transcription
        final = content.input_transcription
        changed = bool((interim and interim.text) or (final and final.text))
        if changed:
            if self.turn_finished:
                self.clear()
            if interim and interim.text:
                # A hypothesis replaces the previous interim, not appends to it.
                self.interim = interim.text
            if final and final.text:
                self.final = (self.final + final.text)[-MAX_LINE_CHARS:]
                self.interim = ""
            self.last_update = now
        if content.turn_complete:
            self.turn_finished = True
        return changed

    @property
    def text(self):
        return (self.final + self.interim)[-MAX_LINE_CHARS:]

    def clear(self):
        self.final, self.interim = "", ""
        self.turn_finished = False


def make_config(language):
    languages = [item.strip() for item in language.split(",") if item.strip()]
    if languages == ["auto"]:
        languages = []
    return types.LiveConnectConfig(
        response_modalities=["TEXT"],
        realtime_input_config=types.RealtimeInputConfig(
            automatic_activity_detection=types.AutomaticActivityDetection(
                start_of_speech_sensitivity=types.StartSensitivity.START_SENSITIVITY_LOW,
                end_of_speech_sensitivity=types.EndSensitivity.END_SENSITIVITY_HIGH,
                prefix_padding_ms=200,
                silence_duration_ms=500,
            ),
        ),
        input_audio_transcription=types.AudioTranscriptionConfig(
            language_codes=languages,
        ),
    )


async def run_connected_session(session, capture, broadcaster, translation=None, meeting=None):
    loop = asyncio.get_running_loop()
    state = TranscriptState(last_update=loop.time())

    async def sender():
        silent_streak = 0
        while True:
            chunk = await asyncio.to_thread(capture.get_pcm16_chunk, 1.0)
            if chunk is None:
                print("오디오 입력 없음 - 입력 장치와 사운드 라우팅을 확인하세요.")
                continue
            samples = np.frombuffer(chunk, dtype=np.int16).astype(np.int32)
            peak = np.abs(samples).max()
            if peak < 50:
                silent_streak += 1
                if silent_streak in (10, 50) or silent_streak % 200 == 0:
                    print("입력 오디오가 무음입니다. 영상 재생과 사운드 출력을 확인하세요.")
            else:
                if silent_streak:
                    print("오디오 신호 감지됨 - 전사 중")
                silent_streak = 0
            await session.send_realtime_input(
                audio=types.Blob(data=chunk, mime_type="audio/pcm;rate=16000")
            )

    async def receiver():
        while True:
            # receive() ends at turn_complete; continue on this connection so
            # every sentence does not force a reconnect and lose queued audio.
            async for response in session.receive():
                content = response.server_content
                if content is None:
                    continue
                if state.update(content, loop.time()):
                    if translation is None:
                        await broadcaster.push_transcript(
                            state.text, is_final=not bool(state.interim)
                        )
                    if content.input_transcription and content.input_transcription.text:
                        source = content.input_transcription.text
                        print(f"전사: {source}")
                        if meeting is not None:
                            await meeting.submit(source)
                        if translation is not None:
                            await translation.submit(source)
            await asyncio.sleep(0.01)

    async def idle_line_reset():
        while True:
            await asyncio.sleep(0.5)
            if translation is None and state.text and loop.time() - state.last_update > LINE_RESET_IDLE_SECONDS:
                state.clear()
                await broadcaster.push_transcript("")

    tasks = [
        asyncio.create_task(sender()),
        asyncio.create_task(receiver()),
        asyncio.create_task(idle_line_reset()),
        asyncio.create_task(asyncio.sleep(SESSION_SECONDS)),
    ]
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def run_transcription(client, capture, broadcaster, args, translation=None, meeting=None,
                            auth_refresher=None):
    config = make_config(args.language)
    while True:
        try:
            if auth_refresher is not None:
                credentials = auth_refresher.credentials
                if credentials.expired or not credentials.token:
                    # The Live SDK refreshes synchronously. Refresh on a worker
                    # thread first so local UI connections remain responsive.
                    await auth_refresher.refresh_if_needed(auth_refresher.generation)
            async with client.aio.live.connect(model=args.model, config=config) as session:
                if not session.setup_complete:
                    raise RuntimeError("Google 전사 세션 초기화가 완료되지 않았습니다.")
                capture.discard_pending()
                mode = "오디오 전사" if translation is None else "전사 → 한국어 번역 자막"
                print(f"Transcribe Live 연결됨 ({args.language}) - {mode}을 시작합니다.")
                await run_connected_session(session, capture, broadcaster, translation, meeting)
                print("전사 세션을 갱신합니다.")
        except errors.ClientError as exc:
            if exc.code == 401 and auth_refresher is not None:
                try:
                    await auth_refresher.refresh_if_needed(auth_refresher.generation)
                except Exception:
                    pass
            print(f"전사 API 연결 오류 (code={exc.code}) - 연결 서버를 유지하고 재시도합니다.")
            await broadcaster.push("음성 인식 연결을 복구하는 중입니다. 잠시만 기다려 주세요.", "")
            await asyncio.sleep(3 if exc.code in (401, 408, 429) else 30)
        except ConnectionClosed as exc:
            if exc.rcvd and exc.rcvd.code in (1007, 1008):
                reason = (exc.rcvd.reason or "").lower()
                if auth_refresher is not None and any(word in reason for word in ("auth", "credential", "expired")):
                    try:
                        await auth_refresher.refresh_if_needed(auth_refresher.generation)
                    except Exception:
                        pass
                print("전사 세션을 다시 확인합니다 - 연결 서버는 유지됩니다.")
                await broadcaster.push("음성 인식 연결을 복구하는 중입니다. 잠시만 기다려 주세요.", "")
                await asyncio.sleep(10)
                continue
            print(f"전사 연결 끊김 - 3초 후 다시 연결합니다: {exc}")
            await asyncio.sleep(3)
        except (OSError, errors.ServerError) as exc:
            print(f"전사 연결 오류 - 3초 후 다시 연결합니다: {exc}")
            await asyncio.sleep(3)
        except (GoogleAuthError, InvalidHandshake, RuntimeError) as exc:
            print(f"전사 인증/연결 갱신 오류 ({type(exc).__name__}) - 서버를 유지하고 재시도합니다.")
            await broadcaster.push("음성 인식 연결을 복구하는 중입니다. 잠시만 기다려 주세요.", "")
            await asyncio.sleep(10)


async def async_main(client, capture, args, credentials=None):
    broadcaster = None
    tasks = []
    try:
        auth_refresher = OAuthRefresher(credentials) if credentials is not None else None
        text_translator = KoreanTextTranslator(client, args.translation_model, auth_refresher)
        if args.check_auth:
            async with client.aio.live.connect(
                model=args.model, config=make_config(args.language)
            ) as session:
                if not session.setup_complete:
                    raise RuntimeError("Google 전사 세션 초기화가 완료되지 않았습니다.")
                print("Google OAuth 인증 및 Transcribe Live 모델 연결 확인 완료")
            if not args.transcript_only:
                sample = await text_translator.translate("こんにちは。")
                print(f"한국어 번역 모델 연결 확인 완료 ({args.translation_model}): {sample}")
            return
        broadcaster = SubtitleBroadcaster(token=ensure_extension_token(Path(__file__).resolve().parent))
        meeting = MeetingAssistant(
            client, broadcaster, model=args.meeting_model, enabled=args.meeting,
            reply_language=args.reply_language, context=args.meeting_context,
            auth_refresher=auth_refresher,
        )
        broadcaster.on_control = meeting.handle_control
        await broadcaster.send_event(meeting.snapshot)
        await broadcaster.start()
        translation = None
        if args.transcript_only:
            print("원문 전사 모드")
        else:
            show_original = os.getenv("SHOW_ORIGINAL", "false").lower() in ("true", "1", "yes")
            translation = KoreanSubtitlePipeline(text_translator, broadcaster, show_original)
            print(f"한국어 번역 모델: {args.translation_model}")
        tasks = [
            asyncio.create_task(meeting.run()),
            asyncio.create_task(run_transcription(
                client, capture, broadcaster, args, translation, meeting, auth_refresher)),
        ]
        if translation is not None:
            tasks.append(asyncio.create_task(translation.run()))
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if broadcaster is not None:
            await broadcaster.stop()
        await client.aio.aclose()


def main():
    parser = argparse.ArgumentParser(description="Google OAuth 기반 실시간 전사 → 한국어 번역 자막")
    parser.add_argument("--list-devices", action="store_true", help="입력 장치 목록")
    parser.add_argument("--check-auth", action="store_true", help="오디오 전송 없이 OAuth·모델 연결 확인")
    parser.add_argument("--language", default=os.getenv("TRANSCRIPTION_LANGUAGE_CODES", "auto"),
                        help="전사 언어 (ja-JP, ko-KR, auto 또는 쉼표로 여러 언어)")
    parser.add_argument("--project", default=None, help="Google Cloud 프로젝트 ID")
    parser.add_argument("--account", default=None, help="기존 gcloud OAuth 로그인 계정")
    parser.add_argument("--location", default=os.getenv("GOOGLE_CLOUD_LOCATION", "global"))
    parser.add_argument("--model", default=os.getenv("TRANSCRIPTION_MODEL", "gemini-3.5-transcribe-live"))
    parser.add_argument("--translation-model", default=os.getenv("TRANSLATION_MODEL", "gemini-3.5-flash-lite"))
    parser.add_argument("--transcript-only", action="store_true", help="한국어 번역 없이 원문 전사만 표시")
    parser.add_argument("--meeting", action="store_true",
                        default=os.getenv("MEETING_ASSISTANT_ENABLED", "false").lower() in ("true", "1", "yes"),
                        help="회의 답변 도우미를 켠 상태로 시작")
    parser.add_argument("--reply-language", choices=("auto", "ko"),
                        default=os.getenv("MEETING_REPLY_LANGUAGE", "auto"),
                        help="답변 후보 언어: auto=상대방 언어와 한국어 뜻, ko=한국어")
    parser.add_argument("--meeting-context", default=os.getenv("MEETING_CONTEXT", ""),
                        help="회의 배경/목표 (선택)")
    parser.add_argument("--meeting-model", default=os.getenv("MEETING_MODEL", "gemini-3.5-flash-lite"))
    args = parser.parse_args()
    if args.list_devices:
        list_input_devices()
        return 0

    client, capture = None, None
    try:
        credentials, project, source = load_google_auth(args.project, args.account)
        client = genai.Client(
            enterprise=True, credentials=credentials,
            project=project, location=args.location,
        )
        print(f"인증: {source} / 프로젝트: {project} / 모델: {args.model}")
        if not args.check_auth:
            override = os.getenv("AUDIO_DEVICE_INDEX", "").strip()
            if override:
                device_index = int(override)
                print(f"입력 장치 사용 (수동 지정): index {device_index}")
            else:
                device_index, device_info = find_input_device("BlackHole")
                if device_index is None:
                    raise RuntimeError(
                        "BlackHole 입력 장치를 찾을 수 없습니다. --list-devices로 확인 후 "
                        ".env에 AUDIO_DEVICE_INDEX를 설정하세요."
                    )
                print(f"입력 장치 사용: [{device_index}] {device_info['name']}")
            capture = AudioCapture(device_index)
            capture.start()
        asyncio.run(async_main(client, capture, args, credentials))
    except KeyboardInterrupt:
        print("오디오 전사를 종료했습니다.")
    except Exception as exc:
        print(f"실행 오류: {exc}", file=sys.stderr)
        return 1
    finally:
        if capture is not None:
            capture.stop()
        if client is not None:
            client.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
