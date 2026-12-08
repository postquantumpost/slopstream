"""The single page web interface served by the WebUI thread."""

from slopstream_common import COLORS, COPIED_FEEDBACK_MILLISECONDS

WEB_PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>slopstream</title>
<style>
  :root { color-scheme: dark; /*COLORS*/ }
  html, body { margin: 0; height: 100%; font-family: sans-serif; background: var(--background); color: var(--text); }
  a { color: var(--link); }
  body { display: flex; flex-direction: column; box-sizing: border-box; padding: 8px 12px; }
  #header { display: flex; align-items: center; gap: 6px; }
  #app_name { font-size: 2em; font-weight: bold; margin-right: auto; }
  #web_url { overflow-wrap: anywhere; }
  #media_name { font-size: 1.4em; font-weight: bold; margin-top: 8px; overflow-wrap: anywhere; }
  #media_path { overflow-wrap: anywhere; }
  #controls { margin-top: 10px; }
  button { padding: 4px 8px; font-size: 1em; color: var(--text); background: var(--button_background);
    border: 1px solid var(--button_border); border-radius: 3px; }
  button:hover:enabled { background: var(--button_hover_background); }
  button:disabled, #controls button.active:disabled { color: var(--disabled_text); border-color: var(--disabled_text);
    background: var(--button_background); }
  #controls button { min-width: 6.5em; margin-right: 6px; }
  #controls button.active { box-shadow: inset 0 2px 4px rgba(0,0,0,0.5); background: var(--button_active_background); }
  #status_text { margin-top: 10px; overflow-wrap: anywhere; }
  /* The application image takes the space left over, pushing the lines below to the bottom. */
  #image_area { flex: 1 1 0; min-height: 0; margin-top: 8px; }
  #app_image { display: block; width: 100%; height: 100%; object-fit: scale-down; }
</style>
</head>
<body>
<div id="header"><div id="app_name">slopstream</div><a id="web_url" target="_blank" rel="noopener"></a>
<button id="copy_url" hidden></button></div>
<div id="image_area"><img id="app_image" src="/slopstream.jpeg" alt="slopstream"
 onerror="this.hidden = true"></div>
<div id="media_name"></div>
<div id="media_path"></div>
<div id="controls"></div>
<div id="status_text"></div>
<div id="version_text"></div>
<audio id="player" preload="auto"></audio>
<script>
"use strict";
const SYNC_TOLERANCE_SECONDS = 0.5;  // seconds of drift from the server clock before seeking
const COPIED_FEEDBACK_MILLISECONDS = /*COPIED_FEEDBACK_MILLISECONDS*/;
const byId = (id) => document.getElementById(id);
const audio = byId("player");
const shownButtons = new Map();  // container id -> comma separated actions shown in it
let latest = null;
let loadedMediaUrl = "";
let audioBlocked = false;  // the browser refused to start audio without a user gesture
let closedMessage = "";  // set once this web interface is closed
let copyFeedbackTimer = null;  // restores the copy button label after a copy

function renderStatusText() {
  if (closedMessage) {
    byId("status_text").textContent = closedMessage;
    return;
  }
  if (!latest) { return; }
  byId("status_text").textContent = audioBlocked
    ? latest.status_text + " \\u2014 click anywhere to hear it in this browser"
    : latest.status_text;
}

// Create the buttons for actions inside container, keeping keepFirst children in place.
function renderButtons(container, actions, labels, onClick, keepFirst) {
  const key = actions.join(",");
  if (shownButtons.get(container.id) === key) { return; }
  shownButtons.set(container.id, key);
  while (container.children.length > keepFirst) { container.lastChild.remove(); }
  for (const action of actions) {
    const button = document.createElement("button");
    button.textContent = labels[action] || action;
    button.dataset.action = action;
    button.addEventListener("click", () => onClick(action));
    container.appendChild(button);
  }
}

function render(s) {
  if (closedMessage) { return; }
  latest = s;
  byId("app_name").textContent = s.app_name;
  byId("media_name").textContent = s.display_media_name;
  byId("media_path").textContent = s.display_media_path;
  byId("version_text").textContent = s.version_text;
  const webUrl = byId("web_url");
  if (webUrl.getAttribute("href") !== s.web_url) {
    webUrl.href = s.web_url;
    webUrl.textContent = s.web_url;
  }
  webUrl.hidden = !s.web_url;
  const copyUrl = byId("copy_url");
  copyUrl.hidden = !s.web_url;
  if (copyFeedbackTimer === null) { copyUrl.textContent = s.button_labels.copy_url; }
  renderButtons(byId("header"), s.interface_controls, s.button_labels, interfaceAction, 3);
  const controls = byId("controls");
  renderButtons(controls, s.controls, s.button_labels, perform, 0);
  for (const button of controls.children) {
    button.classList.toggle("active", button.dataset.action === s.active_control);
  }
  syncAudio(s);
  renderStatusText();
}

// The server owns the playback clock; this browser's audio follows it.
function syncAudio(s) {
  if (s.media_url !== loadedMediaUrl) {
    loadedMediaUrl = s.media_url;
    audio.pause();
    if (s.media_url) {
      audio.src = s.media_url;
    } else {
      audio.removeAttribute("src");
      audio.load();
    }
  }
  if (!s.media_url) { return; }
  if (Math.abs(audio.currentTime - s.position_seconds) > SYNC_TOLERANCE_SECONDS) {
    audio.currentTime = s.position_seconds;
  }
  if (s.state !== "playing") {
    audioBlocked = false;
    if (!audio.paused) { audio.pause(); }
    return;
  }
  if (audio.paused) {
    audio.play().then(() => {
      audioBlocked = false;
      renderStatusText();
    }).catch((error) => {
      if (error.name === "NotAllowedError") {
        audioBlocked = true;
        renderStatusText();
      }
    });
  }
}

document.addEventListener("click", () => {
  if (audioBlocked && latest && !closedMessage) { syncAudio(latest); }
});

async function perform(action) {
  try {
    const response = await fetch("/api/" + encodeURIComponent(action), { method: "POST" });
    if (!response.ok) { byId("status_text").textContent = action + " failed: " + response.status; }
  } catch (error) {
    byId("status_text").textContent = action + " failed: " + error;
  }
}

// Close only this web interface: its event stream and its audio.
function closeInterface(message) {
  if (closedMessage) { return; }
  closedMessage = message;
  events.close();
  audio.pause();
  audio.removeAttribute("src");
  audio.load();
  for (const button of document.querySelectorAll("button")) { button.disabled = true; }
  renderStatusText();
}

function interfaceAction(action) {
  if (action === "quit") {
    closeInterface("this web interface is closed \\u2014 reload the page to reconnect");
  } else {
    perform(action);  // the server answers by closing every interface
  }
}

// Open another web interface in a new window; this one stays as it is.
byId("web_url").addEventListener("click", (event) => {
  event.preventDefault();
  const features = "noopener,popup,width=" + window.outerWidth + ",height=" + window.outerHeight;
  window.open(event.currentTarget.href, "_blank", features);
});

// Copy the web interface address to every clipboard this browser can reach.
// Selecting the text fills the X11 PRIMARY selection, the copy command fills CLIPBOARD,
// and the Clipboard API (only on https or localhost pages) fills the system clipboard too.
function copyWebUrl() {
  const url = byId("web_url").getAttribute("href");
  if (!url) { return; }
  const scratch = document.createElement("textarea");
  scratch.value = url;
  scratch.setAttribute("readonly", "");
  scratch.style.position = "fixed";
  scratch.style.opacity = "0";
  document.body.appendChild(scratch);
  scratch.select();
  let copied = false;
  try { copied = document.execCommand("copy"); } catch (error) { copied = false; }
  scratch.remove();
  const showResult = (ok) => {
    const copyUrl = byId("copy_url");
    copyUrl.textContent = ok ? latest.button_labels.copied : latest.button_labels.copy_url;
    if (!ok) { byId("status_text").textContent = "copy failed \u2014 the browser keeps its clipboard closed"; }
    clearTimeout(copyFeedbackTimer);
    copyFeedbackTimer = setTimeout(() => {
      copyFeedbackTimer = null;
      copyUrl.textContent = latest.button_labels.copy_url;
      renderStatusText();
    }, COPIED_FEEDBACK_MILLISECONDS);
  };
  if (navigator.clipboard && window.isSecureContext) {
    navigator.clipboard.writeText(url).then(() => showResult(true), () => showResult(copied));
  } else {
    showResult(copied);
  }
}
byId("copy_url").addEventListener("click", copyWebUrl);

const events = new EventSource("/api/events");
events.onmessage = (event) => render(JSON.parse(event.data));
events.addEventListener("close", () => closeInterface("slopstream has exited"));
events.onerror = () => {
  if (!closedMessage) { byId("status_text").textContent = "disconnected \\u2014 reconnecting"; }
};
</script>
</body>
</html>
"""

# The shared dark mode colors become CSS custom properties, such as var(--text).
WEB_PAGE = WEB_PAGE.replace("/*COLORS*/", " ".join(f"--{name}: {color};" for name, color in COLORS.items()))
WEB_PAGE = WEB_PAGE.replace("/*COPIED_FEEDBACK_MILLISECONDS*/", str(COPIED_FEEDBACK_MILLISECONDS))
