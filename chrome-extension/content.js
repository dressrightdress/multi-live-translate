(function () {
  "use strict";

  const EXTENSION_NAME = "Multi Live Translate";
  const ROOT_ID = "jpkr-subtitle-overlay-root";
  const CONTROL_ID = "translation-subtitle-controls";
  const STYLE_ID = "translation-subtitle-styles";
  const WS_URL = "ws://127.0.0.1:8765";
  const INSTANCE_ID = "translation-subtitle-instance";
  // A development reload can otherwise leave two sockets and two control bars.
  if (document.getElementById(INSTANCE_ID)) return;
  const marker = document.createElement("meta");
  marker.id = INSTANCE_ID;
  (document.head || document.documentElement).appendChild(marker);

  let socket = null;
  let authenticated = false;
  let retryDelay = 1000;
  let reconnectTimer = null;
  let layoutPending = false;
  let expanded = false;
  let summaryExpanded = false;
  let draftDirty = false;
  let pendingSettings = null;
  let meetingState = { enabled: false, status: "idle", question: "", summary: "", options: [] };
  let lastReady = null;
  let renderedAnswerKey = "";
  const ui = {};

  function make(tag, className, text) {
    const el = document.createElement(tag);
    if (className) el.className = className;
    if (text !== undefined) el.textContent = text;
    return el;
  }

  function makeButton(className, text) {
    const button = make("button", className, text);
    button.type = "button";
    return button;
  }

  function ensureStyles() {
    if (document.getElementById(STYLE_ID)) return;
    const style = document.createElement("style");
    style.id = STYLE_ID;
    style.textContent = `
      #${ROOT_ID}, #${CONTROL_ID} { all: initial; box-sizing: border-box; font-family: -apple-system, BlinkMacSystemFont, "Apple SD Gothic Neo", "Noto Sans KR", sans-serif; }
      #${ROOT_ID} { position: fixed; display: none; transform: translate(-50%, -100%); z-index: 2147483646; pointer-events: none; padding: 8px 16px; border-radius: 9px; background: rgba(8, 13, 21, .86); text-align: center; box-shadow: 0 3px 18px #0004; }
      #${ROOT_ID}-jp { all: initial; display: block; color: #c3ccd9; font: 400 12px/1.4 -apple-system, "Apple SD Gothic Neo", sans-serif; margin-bottom: 3px; white-space: pre-wrap; overflow-wrap: anywhere; }
      #${ROOT_ID}-jp:empty { display: none; }
      #${ROOT_ID}-ko { all: initial; display: block; color: #fff; font: 650 clamp(15px, 1.4vw, 21px)/1.45 -apple-system, "Apple SD Gothic Neo", sans-serif; white-space: pre-wrap; overflow-wrap: anywhere; text-shadow: 0 1px 3px #0008; }
      #${CONTROL_ID} { position: fixed; z-index: 2147483647; width: 360px; color: #f2f5fa; font-size: 12px; pointer-events: none; text-align: left; color-scheme: dark; }
      #${CONTROL_ID} *, #${CONTROL_ID} *::before, #${CONTROL_ID} *::after { box-sizing: border-box; }
      #${CONTROL_ID} [hidden] { display: none !important; }
      #${CONTROL_ID} button, #${CONTROL_ID} select, #${CONTROL_ID} textarea, #${CONTROL_ID} input { all: initial; box-sizing: border-box; font-family: inherit; font-size: 12px; }
      #${CONTROL_ID} button { cursor: pointer; user-select: none; -webkit-user-select: none; }
      #${CONTROL_ID} button:focus-visible, #${CONTROL_ID} select:focus-visible, #${CONTROL_ID} textarea:focus-visible { outline: 2px solid #8ab5ff; outline-offset: 2px; }
      #${CONTROL_ID} button:disabled { cursor: default; opacity: .45; }
      #${CONTROL_ID} .ts-toolbar { display: flex; align-items: center; gap: 5px; width: fit-content; max-width: 100%; margin-left: auto; padding: 5px; background: rgba(16, 23, 35, .94); border: 1px solid #ffffff24; border-radius: 11px; box-shadow: 0 4px 18px #0004; pointer-events: auto; }
      #${CONTROL_ID} .ts-brand { display: flex; gap: 7px; align-items: center; padding: 5px 6px; color: #f1f5fc; font-size: 11px; font-weight: 650; line-height: 16px; white-space: nowrap; }
      #${CONTROL_ID} .ts-dot { display: inline-block; width: 6px; height: 6px; flex: 0 0 auto; background: #edb765; border-radius: 50%; }
      #${CONTROL_ID}[data-connected="true"] .ts-dot { background: #6cdbb0; }
      #${CONTROL_ID} .ts-caret { color: #a8b5c8; font-size: 10px; margin-left: 2px; }
      #${CONTROL_ID} .ts-meeting-toggle { padding: 5px 8px; border: 1px solid #ffffff20; border-radius: 7px; color: #bbc7d8; font-weight: 600; line-height: 16px; white-space: nowrap; }
      #${CONTROL_ID} .ts-meeting-toggle[aria-pressed="true"] { background: #234f45; color: #aff2d6; border-color: #5fcfa760; }
      #${CONTROL_ID} .ts-panel { display: none; margin-top: 7px; padding: 12px; width: 100%; overflow: auto; overscroll-behavior: contain; background: rgba(16, 23, 35, .97); border: 1px solid #ffffff24; border-radius: 12px; box-shadow: 0 8px 30px #0005; pointer-events: auto; scrollbar-width: thin; }
      #${CONTROL_ID}[data-expanded="true"] .ts-panel { display: block; }
      #${CONTROL_ID} .ts-panel-heading { display: flex; justify-content: space-between; gap: 8px; align-items: center; margin: 0 0 7px; color: #f5f7fc; font-size: 13px; font-weight: 700; line-height: 1.4; }
      #${CONTROL_ID} .ts-heading-meta { display: flex; align-items: center; gap: 8px; }
      #${CONTROL_ID} .ts-connection { color: #9eafc5; font-size: 10px; font-weight: 400; }
      #${CONTROL_ID} .ts-clear-small { padding: 3px 5px; color: #9eafc5; font-size: 10px; font-weight: 400; line-height: 1.4; border: 1px solid #ffffff20; border-radius: 5px; }
      #${CONTROL_ID} .ts-settings { margin-top: 11px; padding-top: 9px; border-top: 1px solid #ffffff16; }
      #${CONTROL_ID} .ts-settings-toggle { color: #9fb6d3; font-size: 11px; font-weight: 500; line-height: 1.5; cursor: pointer; user-select: none; }
      #${CONTROL_ID} .ts-field { display: block; margin-top: 10px; color: #b9c7db; font-size: 11px; line-height: 1.5; }
      #${CONTROL_ID} .ts-select, #${CONTROL_ID} .ts-context { display: block; width: 100%; margin-top: 5px; padding: 8px 9px; color: #f0f4fb; background: #ffffff09; border: 1px solid #ffffff26; border-radius: 7px; line-height: 1.5; }
      #${CONTROL_ID} .ts-select { appearance: auto; -webkit-appearance: auto; }
      #${CONTROL_ID} .ts-select option { color: #f0f4fb; background: #172232; }
      #${CONTROL_ID} .ts-context { min-height: 54px; resize: vertical; max-height: 130px; white-space: pre-wrap; }
      #${CONTROL_ID} .ts-context::placeholder { color: #74859e; opacity: 1; }
      #${CONTROL_ID} .ts-actions { display: flex; gap: 7px; margin-top: 9px; }
      #${CONTROL_ID} .ts-action { padding: 7px 11px; color: #d8e6fb; border: 1px solid #ffffff25; border-radius: 7px; line-height: 1.4; background: #ffffff08; }
      #${CONTROL_ID} .ts-action-primary { background: #2c5281; border-color: #4c78ad; color: #fff; }
      #${CONTROL_ID} .ts-status { color: #9fb0c7; font-size: 10px; line-height: 1.5; white-space: pre-wrap; }
      #${CONTROL_ID} .ts-status[data-error="true"] { color: #ffc0ad; }
      #${CONTROL_ID} .ts-question-meta { display: flex; justify-content: space-between; align-items: center; gap: 10px; margin-top: 8px; }
      #${CONTROL_ID} .ts-question-label { color: #8ca4c3; font-size: 10px; font-weight: 700; line-height: 1.4; }
      #${CONTROL_ID} .ts-summary-toggle { color: #8ca4c3; font-size: 10px; line-height: 1.4; text-decoration: underline; text-underline-offset: 2px; }
      #${CONTROL_ID} .ts-question { margin-top: 3px; color: #f1f5fc; font-size: 12px; font-weight: 600; line-height: 1.5; white-space: pre-wrap; overflow-wrap: anywhere; }
      #${CONTROL_ID} .ts-summary { display: -webkit-box; -webkit-box-orient: vertical; -webkit-line-clamp: 2; overflow: hidden; margin-top: 4px; color: #9eafc5; font-size: 10px; line-height: 1.5; white-space: pre-wrap; overflow-wrap: anywhere; }
      #${CONTROL_ID} .ts-options { display: grid; gap: 7px; margin-top: 8px; }
      #${CONTROL_ID} .ts-option { padding: 8px 9px; border: 1px solid #ffffff1f; border-radius: 8px; background: #ffffff05; }
      #${CONTROL_ID} .ts-option-top { display: flex; justify-content: space-between; gap: 8px; align-items: center; margin-bottom: 5px; }
      #${CONTROL_ID} .ts-option-label { color: #a8cef9; font-size: 10px; font-weight: 700; line-height: 1.4; }
      #${CONTROL_ID} .ts-copy { padding: 3px 6px; color: #b7c9df; background: #ffffff09; border: 1px solid #ffffff1b; border-radius: 5px; font-size: 10px; line-height: 1.4; }
      #${CONTROL_ID} .ts-reply { color: #f0f5fc; font-size: 12px; line-height: 1.5; white-space: pre-wrap; overflow-wrap: anywhere; }
      #${CONTROL_ID} .ts-meaning { margin-top: 4px; color: #9eb0c8; font-size: 11px; line-height: 1.45; white-space: pre-wrap; overflow-wrap: anywhere; }
      #${CONTROL_ID} .ts-footer { margin-top: 8px; color: #71869f; font-size: 9px; line-height: 1.5; }
    `;
    (document.head || document.documentElement).appendChild(style);
  }

  function surface() {
    return document.fullscreenElement || document.body || document.documentElement;
  }

  function largestVisibleVideo() {
    const vw = window.innerWidth;
    const vh = window.innerHeight;
    let best = null;
    let bestArea = 0;
    for (const video of document.querySelectorAll("video")) {
      const rect = video.getBoundingClientRect();
      const width = Math.max(0, Math.min(rect.right, vw) - Math.max(rect.left, 0));
      const height = Math.max(0, Math.min(rect.bottom, vh) - Math.max(rect.top, 0));
      if (width < 160 || height < 90) continue;
      const style = getComputedStyle(video);
      if (style.display === "none" || style.visibility === "hidden") continue;
      if (width * height > bestArea) {
        bestArea = width * height;
        best = rect;
      }
    }
    return best;
  }

  function layout() {
    layoutPending = false;
    if (!ui.controls || !ui.overlay) return;
    const vw = window.innerWidth;
    const vh = window.innerHeight;
    const rect = largestVisibleVideo();
    const width = Math.max(180, Math.min(360, vw - 24));
    let top = 14;
    let left = vw - width - 14;
    if (rect) {
      top = Math.max(12, Math.min(rect.top + 12, vh - 80));
      left = Math.max(12, Math.min(rect.right - width - 12, vw - width - 12));
      const availableLeft = left - Math.max(0, rect.left) - 24;
      const reservePanel = expanded && availableLeft >= 260;
      const captionCenter = reservePanel ? Math.max(0, rect.left) + 12 + availableLeft / 2 : rect.left + rect.width / 2;
      const captionWidth = reservePanel ? availableLeft : rect.width * 0.9;
      ui.overlay.style.left = Math.max(20, Math.min(captionCenter, vw - 20)) + "px";
      ui.overlay.style.top = Math.max(70, Math.min(rect.bottom - Math.max(22, rect.height * 0.075), vh - 20)) + "px";
      ui.overlay.style.width = Math.max(160, Math.min(760, captionWidth, vw - 28)) + "px";
    } else {
      ui.overlay.style.left = "50%";
      ui.overlay.style.top = Math.max(70, vh - 38) + "px";
      ui.overlay.style.width = Math.max(160, Math.min(760, vw - 28)) + "px";
    }
    ui.controls.style.left = left + "px";
    ui.controls.style.top = top + "px";
    ui.controls.style.width = width + "px";
    const availableHeight = Math.max(180, vh - top - 65);
    const narrowVideo = rect && left - Math.max(0, rect.left) - 24 < 260;
    const captionSafeHeight = narrowVideo ? Math.max(150, rect.bottom - top - 155) : availableHeight;
    ui.panel.style.maxHeight = Math.min(660, availableHeight, captionSafeHeight) + "px";
  }

  function scheduleLayout() {
    if (layoutPending) return;
    layoutPending = true;
    requestAnimationFrame(layout);
  }

  function setExpanded(value) {
    expanded = value;
    ui.controls.dataset.expanded = String(expanded);
    ui.brand.setAttribute("aria-expanded", String(expanded));
    ui.caret.textContent = expanded ? "▴" : "▾";
    scheduleLayout();
  }

  function connectionStatus(message, connected) {
    authenticated = connected;
    ui.controls.dataset.connected = String(connected);
    ui.connection.textContent = message;
    ui.brand.title = EXTENSION_NAME + " · " + message;
    ui.meetingToggle.disabled = !connected;
    ui.apply.disabled = !connected;
    ui.clear.disabled = !connected;
    if (!connected) ui.status.textContent = message + ". 전사·번역 프로그램이 켜져 있는지 확인하세요.";
  }

  function settingsPayload() {
    return {
      action: "meeting_settings",
      enabled: !!meetingState.enabled,
      reply_language: ui.language.value === "ko" ? "ko" : "auto",
      context: ui.context.value.trim().slice(0, 2000),
    };
  }

  function sendSettings() {
    const payload = settingsPayload();
    draftDirty = false;
    if (socket && socket.readyState === WebSocket.OPEN && authenticated) {
      socket.send(JSON.stringify(payload));
      pendingSettings = null;
    } else {
      pendingSettings = payload;
    }
  }

  async function copyReply(text, button) {
    const original = button.textContent;
    try {
      try {
        await navigator.clipboard.writeText(text);
      } catch (_) {
        const field = make("textarea");
        field.value = text;
        field.style.cssText = "position:fixed;left:-9999px;top:0;opacity:0;";
        ui.controls.appendChild(field);
        field.select();
        const copied = document.execCommand("copy");
        field.remove();
        button.focus();
        if (!copied) throw new Error("copy unavailable");
      }
      button.textContent = "복사됨";
    } catch (_) {
      button.textContent = "문장을 선택해 복사";
    }
    setTimeout(() => { if (button.isConnected) button.textContent = original; }, 1800);
  }

  function renderMeeting(data) {
    meetingState = {
      enabled: !!data.enabled,
      status: typeof data.status === "string" ? data.status : "idle",
      question: typeof data.question === "string" ? data.question : "",
      summary: typeof data.summary === "string" ? data.summary : "",
      options: Array.isArray(data.options) ? data.options.slice(0, 3) : [],
      error: typeof data.error === "string" ? data.error : "",
    };
    if (meetingState.enabled && meetingState.status === "ready") {
      lastReady = { question: meetingState.question, summary: meetingState.summary, options: meetingState.options };
    } else if (!meetingState.enabled || meetingState.status === "idle") {
      lastReady = null;
    }
    if (!draftDirty && (data.reply_language === "auto" || data.reply_language === "ko")) ui.language.value = data.reply_language;
    if (!draftDirty && typeof data.context === "string" && document.activeElement !== ui.context) ui.context.value = data.context;
    ui.meetingToggle.setAttribute("aria-pressed", String(meetingState.enabled));
    ui.meetingToggle.textContent = meetingState.enabled ? "회의 ON" : "회의 OFF";
    ui.status.dataset.error = String(meetingState.status === "error");
    if (!authenticated) {
      ui.status.textContent = "전사·번역 프로그램에 연결 중입니다.";
    } else if (!meetingState.enabled) {
      ui.status.textContent = "회의 도우미를 켜면 최근 대화를 바탕으로 답변 후보 3개를 표시합니다.";
    } else if (meetingState.status === "analyzing") {
      ui.status.textContent = lastReady
        ? "최근 대화 분석 중 · 아래는 직전 발언의 답변입니다."
        : "최근 대화를 분석하고 답변을 준비하고 있습니다…";
    } else if (meetingState.status === "error") {
      ui.status.textContent = meetingState.error || "답변을 준비하지 못했습니다. 다음 발화를 기다리고 있습니다.";
    } else if (meetingState.status === "ready") {
      ui.status.textContent = "상황에 맞는 답변을 골라 활용하세요.";
    } else {
      ui.status.textContent = "대화를 듣고 있습니다. 상대방의 발화가 들어오면 답변 후보가 나타납니다.";
    }
    const previousAnswer = meetingState.enabled && meetingState.status === "analyzing" && lastReady;
    const showAnswer = meetingState.enabled && (meetingState.status === "ready" || !!previousAnswer);
    const answer = showAnswer ? (previousAnswer || meetingState) : { question: "", summary: "", options: [] };
    ui.questionLabel.hidden = !showAnswer || !answer.question;
    ui.questionLabel.textContent = previousAnswer ? "직전 발언의 답변" : "상대방의 최근 말";
    ui.question.hidden = !showAnswer || !answer.question;
    if (ui.question.textContent !== answer.question) ui.question.textContent = answer.question;
    const hasSummary = showAnswer && !!answer.summary && answer.summary.trim() !== answer.question.trim();
    ui.questionMeta.hidden = !showAnswer || (!answer.question && !hasSummary);
    ui.summaryToggle.hidden = !hasSummary;
    ui.summaryToggle.textContent = summaryExpanded ? "맥락 접기" : "맥락 보기";
    ui.summaryToggle.setAttribute("aria-expanded", String(summaryExpanded));
    ui.summary.hidden = !hasSummary || !summaryExpanded;
    ui.summary.title = answer.summary;
    if (ui.summary.textContent !== answer.summary) ui.summary.textContent = answer.summary;
    const answerKey = showAnswer ? JSON.stringify({ question: answer.question, summary: answer.summary, options: answer.options }) : "";
    if (answerKey !== renderedAnswerKey) {
      renderedAnswerKey = answerKey;
      ui.options.replaceChildren();
      if (showAnswer) {
        answer.options.forEach((option, index) => {
          if (!option || typeof option.reply !== "string" || !option.reply.trim()) return;
          const card = make("div", "ts-option");
          card.dataset.option = String(index + 1);
          const top = make("div", "ts-option-top");
          const label = make("div", "ts-option-label", String(index + 1).padStart(2, "0") + " · " + (typeof option.label === "string" ? option.label : "답변"));
          const copy = makeButton("ts-copy", "복사");
          copy.setAttribute("aria-label", String(index + 1) + "번 답변 복사");
          copy.addEventListener("click", () => copyReply(option.reply, copy));
          top.append(label, copy);
          card.append(top, make("div", "ts-reply", option.reply));
          if (typeof option.meaning_ko === "string" && option.meaning_ko.trim() && option.meaning_ko.trim() !== option.reply.trim()) {
            card.appendChild(make("div", "ts-meaning", option.meaning_ko));
          }
          ui.options.appendChild(card);
        });
      }
    }
    scheduleLayout();
  }

  function createUI() {
    ensureStyles();
    ui.overlay = make("div");
    ui.overlay.id = ROOT_ID;
    ui.overlay.setAttribute("aria-live", "polite");
    ui.original = make("div");
    ui.original.id = ROOT_ID + "-jp";
    ui.korean = make("div");
    ui.korean.id = ROOT_ID + "-ko";
    ui.overlay.append(ui.original, ui.korean);

    ui.controls = make("div");
    ui.controls.id = CONTROL_ID;
    ui.controls.dataset.expanded = "false";
    ui.controls.setAttribute("aria-label", EXTENSION_NAME + " 제어");
    const toolbar = make("div", "ts-toolbar");
    ui.brand = makeButton("ts-brand");
    ui.brand.setAttribute("aria-label", EXTENSION_NAME + " 설정 열기");
    ui.brand.setAttribute("aria-expanded", "false");
    ui.brand.setAttribute("aria-controls", "translation-meeting-panel");
    ui.caret = make("span", "ts-caret", "▾");
    ui.brand.append(make("span", "ts-dot"), make("span", "", EXTENSION_NAME), ui.caret);
    ui.brand.addEventListener("click", () => setExpanded(!expanded));
    ui.meetingToggle = makeButton("ts-meeting-toggle", "회의 OFF");
    ui.meetingToggle.id = "translation-meeting-toggle";
    ui.meetingToggle.setAttribute("aria-pressed", "false");
    ui.meetingToggle.disabled = true;
    ui.meetingToggle.addEventListener("click", () => {
      meetingState.enabled = !meetingState.enabled;
      ui.meetingToggle.setAttribute("aria-pressed", String(meetingState.enabled));
      ui.meetingToggle.textContent = meetingState.enabled ? "회의 ON" : "회의 OFF";
      if (meetingState.enabled) setExpanded(true);
      sendSettings();
    });
    toolbar.append(ui.brand, ui.meetingToggle);

    ui.panel = make("div", "ts-panel");
    ui.panel.id = "translation-meeting-panel";
    const heading = make("div", "ts-panel-heading");
    ui.connection = make("span", "ts-connection", "연결 중");
    const headingMeta = make("div", "ts-heading-meta");
    headingMeta.appendChild(ui.connection);
    heading.append(make("span", "", "회의 답변 도우미"), headingMeta);
    ui.panel.appendChild(heading);

    const languageLabel = make("label", "ts-field", "답변 언어");
    languageLabel.htmlFor = "translation-meeting-language";
    ui.language = make("select", "ts-select");
    ui.language.id = "translation-meeting-language";
    const auto = make("option", "", "상대방 언어 + 한국어 뜻");
    auto.value = "auto";
    const korean = make("option", "", "한국어");
    korean.value = "ko";
    ui.language.append(auto, korean);
    ui.language.addEventListener("change", () => { draftDirty = true; });
    languageLabel.appendChild(ui.language);
    const contextLabel = make("label", "ts-field", "회의 목표·배경 (선택)");
    contextLabel.htmlFor = "translation-meeting-context";
    ui.context = make("textarea", "ts-context");
    ui.context.id = "translation-meeting-context";
    ui.context.rows = 2;
    ui.context.maxLength = 2000;
    ui.context.placeholder = "예: 다음 주 일정 조율. 금요일 오전은 참석 가능";
    ui.context.addEventListener("input", () => { draftDirty = true; });
    contextLabel.appendChild(ui.context);
    ui.apply = makeButton("ts-action ts-action-primary", "설정 적용");
    ui.apply.id = "translation-meeting-apply";
    ui.apply.disabled = true;
    ui.apply.addEventListener("click", () => {
      sendSettings();
      ui.status.textContent = "설정을 적용하고 있습니다…";
    });
    ui.clear = makeButton("ts-clear-small", "대화 초기화");
    ui.clear.id = "translation-meeting-clear";
    ui.clear.disabled = true;
    ui.clear.addEventListener("click", () => {
      if (socket && socket.readyState === WebSocket.OPEN && authenticated) socket.send(JSON.stringify({ action: "meeting_clear" }));
    });
    headingMeta.appendChild(ui.clear);
    const actions = make("div", "ts-actions");
    actions.appendChild(ui.apply);
    ui.status = make("div", "ts-status");
    ui.status.id = "translation-meeting-status";
    ui.status.setAttribute("role", "status");
    ui.questionLabel = make("div", "ts-question-label", "상대방의 최근 말");
    ui.questionMeta = make("div", "ts-question-meta");
    ui.summaryToggle = makeButton("ts-summary-toggle", "맥락 보기");
    ui.summaryToggle.id = "translation-meeting-summary-toggle";
    ui.summaryToggle.setAttribute("aria-controls", "translation-meeting-summary");
    ui.summaryToggle.setAttribute("aria-expanded", "false");
    ui.summaryToggle.addEventListener("click", () => {
      summaryExpanded = !summaryExpanded;
      ui.summary.hidden = !summaryExpanded;
      ui.summaryToggle.textContent = summaryExpanded ? "맥락 접기" : "맥락 보기";
      ui.summaryToggle.setAttribute("aria-expanded", String(summaryExpanded));
      scheduleLayout();
    });
    ui.questionMeta.append(ui.questionLabel, ui.summaryToggle);
    ui.question = make("div", "ts-question");
    ui.question.id = "translation-meeting-question";
    ui.summary = make("div", "ts-summary");
    ui.summary.id = "translation-meeting-summary";
    ui.options = make("div", "ts-options");
    ui.options.id = "translation-meeting-options";
    ui.settings = make("details", "ts-settings");
    ui.settings.id = "translation-meeting-settings";
    ui.settings.open = false;
    const settingsSummary = make("summary", "ts-settings-toggle", "답변 언어·회의 배경 설정");
    ui.settings.append(settingsSummary, languageLabel, contextLabel, actions);
    ui.settings.addEventListener("toggle", scheduleLayout);
    ui.panel.append(ui.status, ui.questionMeta, ui.question, ui.summary, ui.options, ui.settings,
      make("div", "ts-footer", "답변 후보를 검토한 뒤 상황에 맞게 활용하세요."));
    ui.controls.append(toolbar, ui.panel);
    for (const type of ["click", "dblclick", "mousedown", "mouseup", "pointerdown", "pointerup", "keydown", "keyup"]) {
      ui.controls.addEventListener(type, event => event.stopPropagation());
    }
    surface().append(ui.overlay, ui.controls);
    renderMeeting(meetingState);
    connectionStatus("연결 중", false);
    layout();
  }

  function updateText(korean, original) {
    ui.korean.textContent = typeof korean === "string" ? korean : "";
    ui.original.textContent = typeof original === "string" ? original : "";
    ui.overlay.style.display = ui.korean.textContent || ui.original.textContent ? "block" : "none";
    scheduleLayout();
  }

  function connect() {
    if (reconnectTimer) clearTimeout(reconnectTimer);
    reconnectTimer = null;
    if (document.visibilityState === "hidden") {
      connectionStatus("이 탭에서 대기", false);
      return;
    }
    connectionStatus("연결 중", false);
    const ws = new WebSocket(WS_URL);
    socket = ws;
    ws.onopen = () => {
      if (socket !== ws) return;
      connectionStatus("서버 확인 중", false);
      // Never log the token or this handshake message.
      ws.send(JSON.stringify({ action: "hello", token: globalThis.TRANSLATION_SUBTITLE_TOKEN || "" }));
    };
    ws.onmessage = event => {
      if (socket !== ws) return;
      try {
        const data = JSON.parse(event.data);
        if (data.type === "connection") {
          if (data.status === "connected") {
            retryDelay = 1000;
            connectionStatus("연결됨", true);
            if (pendingSettings) {
              ws.send(JSON.stringify(pendingSettings));
              pendingSettings = null;
            }
          } else {
            connectionStatus("연결 확인 필요", false);
          }
          return;
        }
        if (data.type === "meeting") {
          renderMeeting(data);
          return;
        }
        if (Object.prototype.hasOwnProperty.call(data, "ko") || Object.prototype.hasOwnProperty.call(data, "jp")) {
          updateText(data.ko, data.jp);
        }
      } catch (_) {
        // Malformed local messages must not break the video or expose content.
      }
    };
    ws.onclose = () => {
      if (socket !== ws) return;
      authenticated = false;
      if (document.visibilityState === "hidden") {
        connectionStatus("이 탭에서 대기", false);
        return;
      }
      connectionStatus("다시 연결 중", false);
      reconnectTimer = setTimeout(connect, retryDelay);
      retryDelay = Math.min(retryDelay * 1.5, 10000);
    };
    ws.onerror = () => ws.close();
  }

  createUI();
  document.addEventListener("fullscreenchange", () => {
    const target = surface();
    target.append(ui.overlay, ui.controls);
    scheduleLayout();
  });
  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "hidden") {
      if (reconnectTimer) clearTimeout(reconnectTimer);
      reconnectTimer = null;
      const previous = socket;
      socket = null;
      if (previous) previous.close();
      updateText("", "");
      connectionStatus("이 탭에서 대기", false);
    } else if (!socket || socket.readyState > WebSocket.OPEN) {
      connect();
    }
  });
  window.addEventListener("resize", scheduleLayout, { passive: true });
  document.addEventListener("scroll", scheduleLayout, { passive: true, capture: true });
  // SPA video layouts can resize without a viewport resize or scroll event.
  setInterval(scheduleLayout, 1000);
  connect();
})();
