# Multi Live Translate

Live Korean captions for meetings and videos in multiple languages on macOS. A Python process captures system audio, detects the spoken language, and sends translated captions to a Chrome extension. An optional meeting panel summarizes recent speech and suggests three replies you can copy.

영어, 일본어 등 여러 언어의 회의나 영상을 들으면서 크롬 화면에 한국어 자막을 띄우는 macOS 도구입니다. 입력 언어를 자동으로 감지하며, 회의 모드에서는 최근 발언의 요지와 복사할 수 있는 답변 후보 세 개를 보여 줍니다.

![Korean captions and three suggested English replies in the Chrome overlay](docs/meeting-demo.png)

*A simulated English-language meeting with Korean captions and suggested replies.*

## What it does

- Shows Korean captions with optional source text. It detects the input language by default and also accepts explicit language hints.
- Streams audio to Gemini 3.5 Transcribe Live. A separate queue translates finalized utterances with Gemini 3.5 Flash-Lite while transcription continues.
- Suggests replies in the speaker’s language with Korean meanings, or in Korean. You can supply meeting context and clear it between calls. Replies are copied manually.
- Serves captions over an authenticated WebSocket on `127.0.0.1`. The token is generated per local installation.

## Quick start

### 1. Set up macOS audio and Google Cloud

Install Python 3.11, Chrome, the Google Cloud CLI, and [BlackHole 2ch](https://github.com/ExistentialAudio/BlackHole). In **Audio MIDI Setup**, create a Multi-Output Device with both BlackHole 2ch and your speakers or headphones. Select it as the macOS sound output. The tool captures sound routed to BlackHole, including remote participants’ audio. To include your own microphone, route it into the same input separately.

Use a Google Cloud project with billing, the Agent Platform API (`aiplatform.googleapis.com`), and permission to use both models. Follow the [Google Cloud guide to Application Default Credentials](https://docs.cloud.google.com/docs/authentication/provide-credentials-adc) for local login. Model calls use your project’s quota and billing.

### 2. Install and configure the project

Run these commands from the repository root.

```bash
python3.11 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
cp .env.example .env
gcloud auth application-default login
```

Set `GOOGLE_CLOUD_PROJECT` in `.env` to your project ID. Leave `GOOGLE_OAUTH_ACCOUNT` blank to use Application Default Credentials. Check model access without sending microphone or system audio. The check also makes a short sample translation request.

```bash
python translator.py --check-auth
```

### 3. Load the extension and start a session

Run the following once before loading the extension. It creates the local handshake files used by the Python server and the extension.

```bash
python -c 'from ws_server import ensure_extension_token; ensure_extension_token(".")'
```

1. Open `chrome://extensions`, enable **Developer mode**, select **Load unpacked**, and choose the `chrome-extension` directory. See the [Chrome guide](https://developer.chrome.com/docs/extensions/get-started/tutorial/hello-world#load-unpacked).
2. Start the translator with `python translator.py`. Automatic language detection is enabled by default.
3. Reload the video or meeting tab, then play audio. When the extension shows **연결됨** (Connected), look for captions near the bottom of the video.
4. For reply suggestions, open the **Multi Live Translate** panel and switch **회의 OFF** to **회의 ON**. To stop the translator, press `Ctrl+C` and restore your usual macOS output device.

## Options

| Task | Setting or command |
| --- | --- |
| Find input devices | `python translator.py --list-devices` |
| Choose a device manually | Set `AUDIO_DEVICE_INDEX` in `.env` |
| Supply language hints | `python translator.py --language en-US,ja-JP` |
| Show both source text and Korean | Set `SHOW_ORIGINAL=true` in `.env` |
| View the source transcript only | `python translator.py --transcript-only` |
| Start with meeting mode enabled | `python translator.py --meeting` |
| Suggest replies in Korean | `python translator.py --meeting --reply-language ko` |

## Data flow

BlackHole audio → Gemini streaming transcription → translation and optional reply suggestions → local WebSocket → Chrome overlay.

Audio and the text needed for translation go to Google Cloud. Meeting mode sends recent speech and any context you enter to the reply model. The app keeps meeting history in process memory and prints transcription and translation in the terminal. The extension runs on ordinary webpages and can be restricted to the sites you use via Chrome’s extension settings. On a normal setup, the local server, browser extension and audio capture all run on the same Mac.

## Tests

```bash
python -m unittest discover -v
```

The suite exercises transcript assembly, translation and reconnect behavior, reply validation, credential refresh with mocks, and local WebSocket authentication. The tests use mock model responses and do not require a Cloud account or audio device.

Model documentation is available for [Gemini 3.5 Transcribe Live](https://docs.cloud.google.com/gemini-enterprise-agent-platform/models/gemini/3-5-transcribe) and [Gemini 3.5 Flash-Lite](https://docs.cloud.google.com/gemini-enterprise-agent-platform/models/gemini/3-5-flash-lite).
