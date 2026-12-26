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
  #app_name { font-size: 2em; font-weight: bold; }
  #activity_spinner, #xplayer_pointer { flex: none; width: 38px; height: 38px; color: var(--timeline); }
  #activity_spinner[hidden], #xplayer_pointer[hidden] { display: none; }
  #activity_spinner path, #xplayer_pointer path { fill: none; stroke: currentColor; stroke-width: 2; }
  #activity_spinner .spinner_rotation, #xplayer_pointer .spinner_rotation {
    transform-origin: 0 0; animation: spin 8s linear infinite; }
  @keyframes spin { from { transform: rotate(0deg); } to { transform: rotate(-360deg); } }
  #interface_controls { display: flex; flex: 0 1 auto; min-width: 0; align-items: center;
    justify-content: flex-end; flex-wrap: wrap; gap: 6px; margin-left: auto; }
  #interface_controls button { flex: none; }
  #web_url { min-width: 0; overflow-wrap: anywhere; text-align: right; }
  #tab_bar { display: flex; flex-wrap: wrap; gap: 4px; margin-top: 8px; }
  /* The outlined panel holds the selected tab's page and takes the space left over. */
  #tab_panel { flex: 1 1 0; min-height: 0; display: flex; flex-direction: column; padding: 8px;
    border: 1px solid var(--button_border); }
  .tab_page { flex: 1 1 0; min-height: 0; display: flex; flex-direction: column; }
  .tab_page[hidden] { display: none; }
  .tab_message { margin-top: 8px; overflow-wrap: anywhere; }
  #media_name { font-size: 1.4em; font-weight: bold; margin-top: 8px; overflow-wrap: anywhere; }
  #media_path { overflow-wrap: anywhere; }
  .player_button_row { display: flex; flex-wrap: wrap; align-items: end; gap: 6px; margin-top: 6px; }
  #controls { margin-top: 10px; }
  #record_sources { margin-top: 0; }
  #page_xplayer { justify-content: flex-start; }
  #xplayer_controls { align-self: flex-start; }
  .xplayer_search { display: flex; align-items: center; gap: 6px; align-self: flex-start; margin-bottom: 6px; }
  .xplayer_search input { color: var(--text); background: var(--button_background);
    border: 1px solid var(--button_border); font: inherit; }
  .xplayer_waveforms { display: flex; gap: 6px; margin: 6px 0; }
  .xplayer_waveforms canvas { width: 128px; height: 64px; }
  #xplayer_preview { max-width: 256px; max-height: 256px; align-self: flex-start; }
  .xplayer_row { display: flex; align-items: center; gap: 10px; margin-bottom: 6px; }
  button { padding: 4px 8px; font-size: 1em; color: var(--text); background: var(--button_background);
    border: 1px solid var(--button_border); border-radius: 3px; }
  button:hover:enabled { background: var(--button_hover_background); }
  button:disabled, button.active:disabled { color: var(--disabled_text); border-color: var(--disabled_text);
    background: var(--button_background); }
  .player_button_row button { min-width: 6.5em; }
  button.active { box-shadow: inset 0 2px 4px rgba(0,0,0,0.5); background: var(--button_active_background); }
  #status_text { margin-top: 10px; overflow-wrap: anywhere; }
  #player_playlist { margin-top: 10px; overflow-wrap: anywhere; }
  #player_playlist.active { font-size: 1.4em; font-weight: bold; }
  /* The application image takes the space left over, pushing the lines below to the bottom. */
  #visuals { flex: 1 1 0; min-height: 0; display: flex; }
  .image_area { flex: 1 1 0; min-height: 0; }
  .app_image { display: block; width: 100%; height: 100%; object-fit: scale-down; }
  #volume { flex: 0 0 52px; height: 100%; min-height: 0; stroke: var(--button_border);
    stroke-width: 2; fill: none; touch-action: none; cursor: pointer; }
  #timelines { display: grid; grid-template-columns: max-content minmax(0, 1fr) max-content; column-gap: 6px; }
  .timeline { display: grid; grid-column: 1 / -1; grid-template-columns: subgrid;
    align-items: center; margin-top: 6px; color: var(--timeline); }
  .timeline[hidden] { display: none; }
  #playlist_timeline { color: var(--playlist_timeline); }
  .timeline_elapsed_slot { display: grid; text-align: right; }
  .timeline_elapsed_slot > span { grid-area: 1 / 1; }
  .timeline_elapsed_width { visibility: hidden; }
  .timeline svg { width: 100%; min-width: 0; height: 36px; overflow: visible;
    stroke: currentColor; stroke-width: 2; fill: none; touch-action: none; cursor: pointer; }
  /* The bottom line: the version, then the application-wide status in the space to its right. */
  #bottom_line { display: flex; gap: 16px; margin-top: 6px; }
  #version_text { flex: none; white-space: nowrap; }
  #app_status_text { flex: 1 1 auto; min-width: 0; overflow-wrap: anywhere; }
  #browse_location { overflow-wrap: anywhere; }
  #browse_list { flex: 1 1 0; min-height: 0; overflow: auto; margin-top: 4px;
    border: 1px solid var(--button_border); }
  .browse_entry { display: block; width: 100%; text-align: left; border: 0; border-radius: 0;
    background: var(--background); white-space: pre; }
  .browse_entry[aria-selected="true"] { background: var(--button_active_background); }
  #browse_error { overflow-wrap: anywhere; }
  #browse_buttons, #browse_add_buttons { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 6px; }
  #browse_delete_buttons { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 6px; }
  #browse_search, .list_search { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 6px; }
  #browse_search_terms { flex: 1 1 12em; min-width: 0; color: var(--text);
    background: var(--button_background); border: 1px solid var(--button_border); font: inherit; }
  .list_search input { flex: 1 1 12em; min-width: 0; color: var(--text);
    background: var(--button_background); border: 1px solid var(--button_border); font: inherit; }
  .list_search_status { flex-basis: 100%; overflow-wrap: anywhere; }
  .playlist_slot { display: flex; align-items: center; gap: 8px; }
  .playlist_slot button { min-width: 10em; }
  .playlist_slot .playlist_name { min-width: 0; padding: 0; border: 0; background: none;
    color: var(--text); text-align: left; cursor: pointer; }
  .playlist_slot .playlist_name:disabled { cursor: default; }
  .playlist_slot .playlist_name:disabled { color: var(--text); }
  .playlist_name_input { flex: 1 1 10em; min-width: 0; color: var(--text);
    background: var(--button_background); border: 1px solid var(--button_border); font: inherit; }
  #playlist_list, #playlist_file_list { flex: 1 1 0; min-height: 0; overflow: auto; margin-top: 8px;
    border: 1px solid var(--button_border); }
  #playlist_file_actions, #playlist_list_actions, #playlist_slot_clear_actions, #playlist_slot_append_actions {
    display: flex; flex-wrap: wrap; gap: 6px; margin-top: 6px; }
  #page_auth { overflow: auto; gap: 6px; }
  #auth_first_line { display: flex; gap: 6px; align-items: center; }
  #auth_password { flex: 1; min-width: 0; color: var(--text); background: var(--button_background);
    border: 1px solid var(--button_border); font: inherit; }
  .auth_group { display: flex; flex: 1 1 4em; min-height: 4em; flex-direction: column; gap: 3px; }
  .auth_group select { flex: 1; min-height: 2em; color: var(--text); background: var(--background);
    border: 1px solid var(--button_border); font: inherit; }
  .auth_group button { align-self: flex-start; }
</style>
</head>
<body>
<div id="header"><div id="app_name">slopstream</div>
<svg id="activity_spinner" viewBox="-20 -20 40 40" aria-label="Working" role="status" hidden>
<g class="spinner_rotation">
<path d="M 0 0 L 14 0 M 8 -3.5 L 14 0 L 8 3.5"></path>
<path d="M 0 0 L 14 0 M 8 -3.5 L 14 0 L 8 3.5" transform="rotate(120)"></path>
<path d="M 0 0 L 14 0 M 8 -3.5 L 14 0 L 8 3.5" transform="rotate(240)"></path>
</g></svg>
<svg id="xplayer_pointer" viewBox="-20 -20 40 40" aria-label="Moving external-player input" hidden>
<g class="spinner_rotation"><path d="M -9 -13 L -9 11 L -3 6 L 2 14 L 6 12 L 1 4 L 10 4 Z"></path></g>
</svg>
<div id="interface_controls"><a id="web_url" target="_blank" rel="noopener"></a>
<button id="copy_url" hidden></button></div></div>
<div id="tab_bar"></div>
<div id="tab_panel">
<div class="tab_page" id="page_player" data-tab="player">
<div id="visuals"><div class="image_area"><img class="app_image" src="/slopstream.jpeg" alt="slopstream"
 onerror="this.hidden = true"></div>
<svg id="volume" role="slider" aria-label="Volume" aria-orientation="vertical" aria-valuemin="0"
 aria-valuemax="100" aria-valuenow="100" tabindex="0">
<line id="volume_line"></line><path id="volume_top"></path><path id="volume_bottom"></path>
<g id="volume_marker"><line x1="34.5" y1="0" x2="18" y2="0"></line>
<path d="M 25.5 -3 L 18 0 L 25.5 3"></path></g></svg></div>
<div id="timelines"><div id="timeline" class="timeline" role="group" aria-label="Playback timeline">
<span id="timeline_elapsed_slot" class="timeline_elapsed_slot">
<span id="timeline_elapsed_width" class="timeline_elapsed_width" aria-hidden="true">--:--:--</span>
<span id="timeline_elapsed">00</span></span>
<svg id="timeline_svg" role="slider" aria-label="Media position" aria-valuemin="0" tabindex="0">
<line id="timeline_line"></line><path id="timeline_left"></path><path id="timeline_right"></path>
<g id="timeline_marker"><line x1="0" y1="33.5" x2="0" y2="17"></line>
<path d="M -3 24.5 L 0 17 L 3 24.5"></path></g>
</svg>
<span id="timeline_duration">--:--:--</span>
</div>
<div id="playlist_timeline" class="timeline" role="group" aria-label="Playlist timeline" hidden>
<span class="timeline_elapsed_slot"><span id="playlist_timeline_elapsed_width" class="timeline_elapsed_width"
 aria-hidden="true">--:--:--</span><span id="playlist_timeline_elapsed">00</span></span>
<svg id="playlist_timeline_svg" role="slider" aria-label="Playlist position" aria-valuemin="0" tabindex="0">
<line id="playlist_timeline_line"></line><path id="playlist_timeline_left"></path>
<path id="playlist_timeline_right"></path>
<g id="playlist_timeline_marker"><line x1="0" y1="33.5" x2="0" y2="17"></line>
<path d="M -3 24.5 L 0 17 L 3 24.5"></path></g></svg>
<span id="playlist_timeline_duration">--:--:--</span></div></div>
<div id="media_name"></div>
<div id="media_path"></div>
<div id="controls" class="player_button_row"></div>
<div id="playback_navigation" class="player_button_row"></div>
<div id="playlist_controls" class="player_button_row"><button id="add_playlist"></button></div>
<div id="player_playlist"></div>
<div id="status_text"></div>
</div>
<div class="tab_page" id="page_playlist" data-tab="playlist" hidden>
<div class="playlist_slot"><button id="current_playlist_detail" class="active">showing playlist</button>
<button class="playlist_name" id="playlist_detail_name" disabled>no list selected</button></div>
<div id="playlist_file_list" role="listbox" aria-label="Playlist media files"></div>
<div id="playlist_file_actions">
<button id="play_entry" disabled></button><button id="remove_entry" disabled></button>
<button id="randomize_order" disabled></button>
<button id="randomize_new" disabled></button>
</div>
<div class="list_search" id="playlist_file_search">
<input id="playlist_file_search_terms" type="text" aria-label="Search playlist entries">
<button id="playlist_file_search_start"></button><button id="playlist_file_search_next" disabled></button>
<button id="playlist_file_search_prev" disabled></button>
<button id="playlist_file_search_wrap" aria-pressed="false"></button>
<div class="list_search_status" id="playlist_file_search_status" role="status"></div>
</div>
</div>
<div class="tab_page" id="page_playlists" data-tab="playlists" hidden>
<div class="playlist_slot"><button disabled>playing playlist</button>
<button class="playlist_name" id="playing_playlist_name" disabled>no list selected</button></div>
<div class="playlist_slot"><button id="current_playlist" class="active">showing playlist</button>
<button class="playlist_name" id="current_playlist_name" disabled>no list selected</button></div>
<div class="playlist_slot"><button disabled>A playlist</button>
<button class="playlist_name" id="playlist_a_name" disabled>no list selected</button></div>
<div class="playlist_slot"><button disabled>B playlist</button>
<button class="playlist_name" id="playlist_b_name" disabled>no list selected</button></div>
<div id="playlist_list" role="listbox" aria-label="Playlists"></div>
<div id="playlist_list_actions">
<button id="set_slot_current" disabled></button><button id="set_slot_a" disabled></button>
<button id="set_slot_b" disabled></button>
<button id="play_playlist" disabled></button><button id="remove_playlist" disabled></button>
</div>
<div id="playlist_slot_clear_actions">
<button id="clear_current_playlist_slot" disabled></button>
<button id="clear_a_playlist_slot" disabled></button><button id="clear_b_playlist_slot" disabled></button>
<button id="swap_current_and_a" disabled></button><button id="swap_current_and_b" disabled></button>
<button id="swap_a_and_b" disabled></button>
</div>
<div id="playlist_slot_append_actions">
<button id="append_a_to_showing" disabled></button>
</div>
<div class="list_search" id="playlist_list_search">
<input id="playlist_list_search_terms" type="text" aria-label="Search playlists">
<button id="playlist_list_search_start"></button><button id="playlist_list_search_next" disabled></button>
<button id="playlist_list_search_prev" disabled></button>
<button id="playlist_list_search_wrap" aria-pressed="false"></button>
<div class="list_search_status" id="playlist_list_search_status" role="status"></div>
</div>
</div>
<div class="tab_page" id="page_file_browse" data-tab="file_browse" hidden>
<div id="browse_location"></div>
<div id="browse_list" role="listbox" aria-label="Files and directories"></div>
<div id="browse_error" role="status"></div>
<div id="browse_buttons">
<button id="browse_home" disabled></button><button id="browse_select" disabled></button>
<button id="browse_media" disabled></button><button id="browse_playlist" disabled></button>
</div>
<div id="browse_add_buttons">
<button id="browse_add_current" disabled></button><button id="browse_add_a" disabled></button>
<button id="browse_add_b" disabled></button><button id="browse_recursive" disabled></button>
</div>
<div id="browse_search">
<input id="browse_search_terms" type="text" aria-label="Search terms">
<button id="browse_search_start"></button><button id="browse_search_start_recursive"></button>
<button id="browse_search_next" disabled></button><button id="browse_search_prev" disabled></button>
<button id="browse_search_wrap" aria-pressed="false"></button>
</div>
<div id="browse_delete_buttons">
<button id="browse_delete_media" disabled></button><button id="browse_delete_playlist" disabled></button>
</div>
</div>
<div class="tab_page" id="page_auth" data-tab="auth" hidden>
<div id="auth_first_line"><label for="auth_password">password</label>
<input id="auth_password" type="text" autocomplete="off">
<button id="auth_enforcing" aria-pressed="false">enforcing</button></div>
<div class="auth_group"><label for="auth_local">local MAC addresses</label>
<select id="auth_local" size="3" disabled></select></div>
<div class="auth_group"><label for="auth_allowed">allowed MAC addresses</label>
<select id="auth_allowed" size="3"></select><button id="auth_remove" disabled>remove</button></div>
<div class="auth_group"><label for="auth_active">active MAC addresses</label>
<select id="auth_active" size="3"></select><button id="auth_add" disabled>add</button></div>
<div id="auth_unknown"></div><div id="auth_error" role="status"></div>
</div>
<div class="tab_page" id="page_record" data-tab="record" hidden>
<div id="record_sources" class="player_button_row"></div>
<div id="record_controls" class="player_button_row"></div>
<div id="record_path" class="tab_message"></div>
<div id="record_completion" class="player_button_row"></div>
</div>
<div class="tab_page" id="page_xplayer" data-tab="xplayer" hidden>
<div id="xplayer_controls"></div>
<label class="xplayer_search" for="xplayer_search_text">search
<input id="xplayer_search_text" type="text" disabled></label>
<label class="xplayer_search" for="xplayer_recorded_path">recorded
<input id="xplayer_recorded_path" type="text" readonly></label>
<div class="player_button_row">
<button id="xplayer_trim_play" disabled>trim play</button>
<button id="xplayer_left_trim_1" disabled>left trim 1</button><button id="xplayer_left_trim_2" disabled>left trim 2</button>
<button id="xplayer_right_trim_2" disabled>right trim 2</button><button id="xplayer_right_trim_1" disabled>right trim 1</button>
</div>
<div class="xplayer_waveforms">
<canvas id="xplayer_waveform_first" width="128" height="64" aria-label="First five seconds"></canvas>
<canvas id="xplayer_waveform_last" width="128" height="64" aria-label="Last five seconds"></canvas>
</div>
<img id="xplayer_preview" alt="Selected external player capture" hidden>
<div id="xplayer_window_state" class="tab_message"></div>
</div>
</div>
<div id="bottom_line"><div id="version_text"></div><div id="app_status_text"></div></div>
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
let audioSeekRevision = null;
let audioBlocked = false;  // the browser refused to start audio without a user gesture
let closedMessage = "";  // set once this web interface is closed
let localAppMessage = "";  // this browser's own news for the application status line
let selectedTab = "";  // each web interface picks its own tab
let dismissedRecordPath = "";
let copyFeedbackTimer = null;  // restores the copy button label after a copy
let browseLocation = null;
let browseSelected = null;
let browseEntries = [];
let browseInitialized = false;
let browseRequest = 0;
let browseRecursive = false;
let browseSearchMatches = [];
let browseSearchIndex = -1;
let browseSearchWrap = false;
let browseSearchRecursive = false;
let browseSearchOperation = "";
let browseSearchRequest = 0;
let browseSearchRoots = [];
const busySearchTabs = new Set();
let playlistListKey = null;
let playlistFilesKey = null;
let playlistFileSelected = null;
let playlistSearches = null;
let playlistEdit = null;
let xplayerSearchClearRevision = 0;
let timelineAnchorMilliseconds = 0;
let timelineFrame = null;
let timelineDrag = null;

function timelineTime(seconds) {
  if (seconds === null || !Number.isFinite(seconds)) { return "--:--:--"; }
  const total = Math.max(0, Math.floor(seconds));
  const days = Math.floor(total / 86400);
  const hours = Math.floor(total / 3600) % 24;
  const minutes = Math.floor(total / 60) % 60;
  const remainder = total % 60;
  const parts = days ? [days, hours, minutes, remainder] : hours ? [hours, minutes, remainder]
    : minutes ? [minutes, remainder] : [remainder];
  return parts.map(part => String(part).padStart(2, "0")).join(":");
}

function drawTimeline() {
  if (!latest) { return; }
  const elapsed = latest.state === "playing"
    ? (performance.now() - timelineAnchorMilliseconds) / 1000 : 0;
  const mediaPosition = timelineDrag && timelineDrag.id === "timeline"
    ? timelineDrag.position : latest.position_seconds + elapsed;
  drawTimelineRow("timeline", mediaPosition, latest.duration_seconds, "Playback");
  byId("playlist_timeline").hidden = !latest.playlist_timeline_visible;
  if (latest.playlist_timeline_visible) {
    let position = latest.playlist_position_seconds === null ? null : latest.playlist_position_seconds + elapsed;
    if (timelineDrag && timelineDrag.id === "playlist_timeline") { position = timelineDrag.position; }
    else if (position !== null && timelineDrag && timelineDrag.id === "timeline") {
      position = latest.playlist_position_seconds - latest.position_seconds + mediaPosition;
    }
    drawTimelineRow("playlist_timeline", position, latest.playlist_duration_seconds, "Playlist");
  }
}

function drawTimelineRow(id, positionSeconds, duration, name) {
  const known = duration !== null && Number.isFinite(duration) && duration >= 0;
  const position = positionSeconds === null ? null : Math.max(0, known ? Math.min(duration, positionSeconds)
    : positionSeconds);
  byId(id + "_elapsed").textContent = timelineTime(position);
  const durationText = timelineTime(known ? duration : null);
  byId(id + "_duration").textContent = durationText;
  byId(id + "_elapsed_width").textContent = durationText;
  byId(id).setAttribute("aria-label", name + " position " + timelineTime(position)
    + " of " + durationText);
  const svg = byId(id + "_svg");
  svg.setAttribute("aria-disabled", String(!known || duration <= 0 || !latest.media_path || !!closedMessage));
  svg.setAttribute("aria-valuemax", String(known ? duration : 0));
  svg.setAttribute("aria-valuenow", String(position === null ? 0 : position));
  svg.setAttribute("aria-valuetext", timelineTime(position) + " of " + durationText);
  const width = svg.clientWidth;
  if (width <= 0) { return; }
  const left = 8, right = Math.max(left, width - 8), y = 13;
  svg.setAttribute("viewBox", `0 0 ${width} 36`);
  const line = byId(id + "_line");
  line.setAttribute("x1", left); line.setAttribute("y1", y);
  line.setAttribute("x2", right); line.setAttribute("y2", y);
  byId(id + "_left").setAttribute("d", `M ${left + 10} ${y - 4} L ${left} ${y} L ${left + 10} ${y + 4}`);
  byId(id + "_right").setAttribute("d", `M ${right - 10} ${y - 4} L ${right} ${y} L ${right - 10} ${y + 4}`);
  const marker = byId(id + "_marker");
  marker.setAttribute("visibility", known && position !== null ? "visible" : "hidden");
  if (known && position !== null) {
    const fraction = duration > 0 ? Math.max(0, Math.min(1, position / duration)) : 0;
    marker.setAttribute("transform", `translate(${left + (right - left) * fraction}, 0)`);
  }
}

function animateTimeline() {
  timelineFrame = null;
  drawTimeline();
  if (latest && latest.state === "playing" && !closedMessage) {
    timelineFrame = requestAnimationFrame(animateTimeline);
  }
}

const timelineResize = new ResizeObserver(drawTimeline);
timelineResize.observe(byId("timeline_svg"));
timelineResize.observe(byId("playlist_timeline_svg"));

function timelinePointerPosition(event, drag) {
  const bounds = byId(drag.id + "_svg").getBoundingClientRect();
  const right = Math.max(8, bounds.width - 8);
  if (right <= 8) { return drag.position; }
  return drag.duration * Math.max(0, Math.min(1, (event.clientX - bounds.left - 8) / (right - 8)));
}

async function sendTimelineSeek(drag) {
  try {
    const response = await fetch(drag.id === "timeline" ? "/api/seek_media" : "/api/seek_playlist", {
      method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({position_seconds: drag.position, media_id: drag.mediaId,
        playback_request_id: drag.requestId})
    });
    if (!response.ok) {
      const body = await response.json();
      throw new Error(body.error || response.status);
    }
  } catch (error) {
    localAppMessage = "Timeline seek failed: " + error;
    renderStatusText();
  }
}

for (const id of ["timeline", "playlist_timeline"]) {
  const svg = byId(id + "_svg");
  const begin = () => {
    if (!latest || closedMessage || !latest.media_path) { return null; }
    const duration = id === "timeline" ? latest.duration_seconds : latest.playlist_duration_seconds;
    if (!Number.isFinite(duration) || duration <= 0 || (id !== "timeline" && !latest.playlist_timeline_visible)) {
      return null;
    }
    return {id, duration, position: 0, mediaId: latest.media_id, requestId: latest.playback_request_id};
  };
  svg.addEventListener("pointerdown", (event) => {
    if (event.button !== 0 || timelineDrag) { return; }
    const drag = begin();
    if (!drag) { return; }
    timelineDrag = drag;
    svg.setPointerCapture(event.pointerId);
    svg.focus();
    drag.position = timelinePointerPosition(event, drag);
    drawTimeline();
    event.preventDefault();
  });
  svg.addEventListener("pointermove", (event) => {
    if (!timelineDrag || timelineDrag.id !== id || !svg.hasPointerCapture(event.pointerId)) { return; }
    timelineDrag.position = timelinePointerPosition(event, timelineDrag);
    drawTimeline();
  });
  svg.addEventListener("pointerup", (event) => {
    if (!timelineDrag || timelineDrag.id !== id || !svg.hasPointerCapture(event.pointerId)) { return; }
    const drag = timelineDrag;
    drag.position = timelinePointerPosition(event, drag);
    timelineDrag = null;
    sendTimelineSeek(drag);
    drawTimeline();
  });
  svg.addEventListener("pointercancel", () => { timelineDrag = null; drawTimeline(); });
  svg.addEventListener("keydown", (event) => {
    const drag = begin();
    if (!drag) { return; }
    const position = id === "timeline" ? latest.position_seconds : latest.playlist_position_seconds;
    if (position === null) { return; }
    if (event.key === "Home") { drag.position = 0; }
    else if (event.key === "End") { drag.position = drag.duration; }
    else if (event.key === "ArrowLeft" || event.key === "ArrowDown") { drag.position = Math.max(0, position - 10); }
    else if (event.key === "ArrowRight" || event.key === "ArrowUp") { drag.position = Math.min(drag.duration, position + 10); }
    else { return; }
    event.preventDefault();
    sendTimelineSeek(drag);
  });
}

const volume = byId("volume");
let volumePercent = 100;
function drawVolume() {
  const height = volume.clientHeight;
  if (height <= 0) { return; }
  const top = 12, bottom = Math.max(12, height - 12), x = 14;
  volume.setAttribute("viewBox", `0 0 52 ${height}`);
  const line = byId("volume_line");
  line.setAttribute("x1", x); line.setAttribute("y1", top);
  line.setAttribute("x2", x); line.setAttribute("y2", bottom);
  byId("volume_top").setAttribute("d", `M ${x - 4} ${top + 10} L ${x} ${top} L ${x + 4} ${top + 10}`);
  byId("volume_bottom").setAttribute("d", `M ${x - 4} ${bottom - 10} L ${x} ${bottom} L ${x + 4} ${bottom - 10}`);
  byId("volume_marker").setAttribute("transform", `translate(0, ${bottom - (bottom - top) * volumePercent / 100})`);
  volume.setAttribute("aria-valuenow", String(volumePercent));
}
function setVolume(value) {
  volumePercent = Math.max(0, Math.min(100, Math.round(value)));
  audio.volume = volumePercent / 100;
  drawVolume();
}
function volumeFromPointer(event) {
  const bounds = volume.getBoundingClientRect();
  const bottom = Math.max(13, bounds.height - 12);
  setVolume(100 * (bottom - (event.clientY - bounds.top)) / (bottom - 12));
}
volume.addEventListener("pointerdown", (event) => {
  if (closedMessage || event.button !== 0) { return; }
  volume.setPointerCapture(event.pointerId);
  volume.focus();
  volumeFromPointer(event);
});
volume.addEventListener("pointermove", (event) => {
  if (!closedMessage && volume.hasPointerCapture(event.pointerId)) { volumeFromPointer(event); }
});
volume.addEventListener("keydown", (event) => {
  if (closedMessage) { return; }
  if (event.key === "ArrowUp" || event.key === "ArrowRight") { setVolume(volumePercent + 1); }
  else if (event.key === "ArrowDown" || event.key === "ArrowLeft") { setVolume(volumePercent - 1); }
  else if (event.key === "Home") { setVolume(0); }
  else if (event.key === "End") { setVolume(100); }
  else { return; }
  event.preventDefault();
});
new ResizeObserver(drawVolume).observe(volume);

// The player status line inside the player tab, and the application status line at the bottom.
function renderStatusText() {
  if (latest && !closedMessage) {
    byId("status_text").textContent = audioBlocked
      ? latest.status_text + " \\u2014 click anywhere to hear it in this browser"
      : latest.status_text;
  }
  byId("app_status_text").textContent = closedMessage || localAppMessage || (latest ? latest.app_status_text : "");
}

// A page for a tab that shows only the application image and a message.
function makeMessagePage(tab) {
  const page = document.createElement("div");
  page.className = "tab_page";
  page.id = "page_" + tab;
  page.dataset.tab = tab;
  const imageArea = document.createElement("div");
  imageArea.className = "image_area";
  const image = document.createElement("img");
  image.className = "app_image";
  image.src = "/slopstream.jpeg";
  image.alt = "slopstream";
  image.onerror = () => { image.hidden = true; };
  imageArea.appendChild(image);
  const message = document.createElement("div");
  message.className = "tab_message";
  page.append(imageArea, message);
  return page;
}

function renderTabs(s) {
  const bar = byId("tab_bar");
  const key = s.tabs.join(",");
  if (bar.dataset.tabs !== key) {
    bar.dataset.tabs = key;
    bar.replaceChildren();
    for (const tab of s.tabs) {
      const button = document.createElement("button");
      button.textContent = s.tab_labels[tab] || tab;
      button.dataset.tab = tab;
      button.addEventListener("click", () => selectTab(tab));
      bar.appendChild(button);
      if (!byId("page_" + tab)) { byId("tab_panel").appendChild(makeMessagePage(tab)); }
    }
    if (!s.tabs.includes(selectedTab)) { selectedTab = s.tabs[0]; }
  }
  for (const [tab, text] of Object.entries(s.tab_messages)) {
    const message = document.querySelector("#page_" + tab + " .tab_message");
    if (message) { message.textContent = text; }
  }
  selectTab(selectedTab);
}

function selectTab(tab) {
  const previous = selectedTab;
  if (tab === "record" && previous !== "record" && latest && latest.record_successful) {
    dismissedRecordPath = latest.record_path;
    byId("record_path").textContent = "";
  }
  if (previous !== tab && playlistEdit) { finishPlaylistEdit(true); }
  if (previous === "xplayer" && tab !== "xplayer" && !closedMessage) {
    perform("clear_xplayer_recording");
  }
  selectedTab = tab;
  for (const page of byId("tab_panel").children) { page.hidden = page.dataset.tab !== tab; }
  for (const button of byId("tab_bar").children) { button.classList.toggle("active", button.dataset.tab === tab); }
  if (tab === "file_browse" && !browseInitialized && !closedMessage) {
    browseInitialized = true;
    browseShow(null);
  }
  if ((tab === "playlist" || tab === "playlists") && previous !== tab && !closedMessage) {
    perform("refresh_playlists");
  }
  if (tab === "xplayer" && previous !== "xplayer" && !closedMessage) {
    perform("detect_xplayers");
  }
  updateActivitySpinner();
}

function updateActivitySpinner() {
  const pointerActive = !!(latest && latest.xplayer_input_active);
  const active = pointerActive || latest && (selectedTab === "player"
    ? latest.playlist_duration_calculating
    : busySearchTabs.has(selectedTab));
  byId("activity_spinner").toggleAttribute("hidden", !active);
  byId("xplayer_pointer").toggleAttribute("hidden", !pointerActive);
}

function setSearchBusy(tab, busy) {
  if (busy) { busySearchTabs.add(tab); }
  else { busySearchTabs.delete(tab); }
  updateActivitySpinner();
}

function selectListItem(list, item) {
  for (const other of list.children) { other.setAttribute("aria-selected", String(other === item)); }
}

function toggleListItem(list, item) {
  const selected = item.getAttribute("aria-selected") !== "true";
  selectListItem(list, selected ? item : null);
  return selected;
}

function selectedPlaylistPath() {
  const selected = byId("playlist_list").querySelector('[aria-selected="true"]');
  return selected ? selected.dataset.path : (latest ? latest.playlist_path : "");
}

function selectedPlaylistEntryPath() {
  const selected = byId("playlist_list").querySelector('[aria-selected="true"]');
  return selected ? selected.dataset.path : "";
}

function playlistSearch(name) {
  return {
    list: byId(name === "files" ? "playlist_file_list" : "playlist_list"),
    input: byId(name === "files" ? "playlist_file_search_terms" : "playlist_list_search_terms"),
    status: byId(name === "files" ? "playlist_file_search_status" : "playlist_list_search_status"),
    start: byId(name === "files" ? "playlist_file_search_start" : "playlist_list_search_start"),
    next: byId(name === "files" ? "playlist_file_search_next" : "playlist_list_search_next"),
    prev: byId(name === "files" ? "playlist_file_search_prev" : "playlist_list_search_prev"),
    wrapButton: byId(name === "files" ? "playlist_file_search_wrap" : "playlist_list_search_wrap"),
    matches: [], index: -1, wrap: false, operation: "", name
  };
}

function updatePlaylistSearchButtons(search) {
  const active = !!search.matches.length && !closedMessage;
  search.next.disabled = !active;
  search.prev.disabled = !active;
  search.wrapButton.classList.toggle("active", search.wrap);
  search.wrapButton.setAttribute("aria-pressed", String(search.wrap));
}

function resetPlaylistSearch(search) {
  search.matches = [];
  search.index = -1;
  search.operation = "";
  search.status.textContent = "";
  updatePlaylistSearchButtons(search);
}

function playlistSearchStatus(search, operation) {
  search.operation = operation;
  search.status.textContent = operation.replaceAll("_", " ") + (search.wrap ? " wrap" : "");
}

function movePlaylistSearch(search, direction) {
  if (!search.matches.length) {
    selectListItem(search.list, null);
    search.status.textContent = "no items found";
    updatePlaylistSearchButtons(search);
    return;
  }
  let target = search.index + direction;
  if (search.wrap) { target = (target + search.matches.length) % search.matches.length; }
  if (target < 0 || target >= search.matches.length) {
    selectListItem(search.list, null);
    search.status.textContent = "no items found";
    return;
  }
  const index = search.matches[target];
  const item = search.list.children[index];
  if (!item || item.getAttribute("role") !== "option") { return; }
  search.index = target;
  selectListItem(search.list, item);
  item.scrollIntoView({block: "nearest"});
  search.status.textContent = "item found";
  updatePlaylistSearchButtons(search);
  if (search.name === "files") {
    playlistFileSelected = index;
    byId("remove_entry").disabled = false;
  } else {
    updatePlaylistListButtons();
  }
}

function playlistSearchAction(search, action) {
  if (action === "search_wrap") {
    search.wrap = !search.wrap;
    updatePlaylistSearchButtons(search);
    if (search.operation) { playlistSearchStatus(search, search.operation); }
    return;
  }
  if (action === "search") {
    const tab = search.name === "files" ? "playlist" : "playlists";
    setSearchBusy(tab, true);
    requestAnimationFrame(() => {
      try {
        const terms = search.input.value.toLocaleLowerCase();
        search.matches = [...search.list.children].flatMap((item, index) =>
          item.getAttribute("role") === "option" && terms && item.textContent.toLocaleLowerCase().includes(terms)
            ? [index] : []);
        search.index = -1;
        playlistSearchStatus(search, "search");
        movePlaylistSearch(search, 1);
      } finally {
        setSearchBusy(tab, false);
      }
    });
    return;
  }
  const tab = search.name === "files" ? "playlist" : "playlists";
  setSearchBusy(tab, true);
  requestAnimationFrame(() => {
    try {
      const direction = action === "search_next" ? 1 : -1;
      playlistSearchStatus(search, action);
      movePlaylistSearch(search, direction);
    } finally {
      setSearchBusy(tab, false);
    }
  });
}

function setupPlaylistSearches() {
  if (playlistSearches) { return; }
  playlistSearches = {files: playlistSearch("files"), playlists: playlistSearch("playlists")};
  for (const search of Object.values(playlistSearches)) {
    if (!latest) { continue; }
    search.start.textContent = latest.button_labels.browse_search;
    search.next.textContent = latest.button_labels.browse_search_next;
    search.prev.textContent = latest.button_labels.browse_search_prev;
    search.wrapButton.textContent = latest.button_labels.browse_search_wrap;
    search.start.addEventListener("click", () => playlistSearchAction(search, "search"));
    search.next.addEventListener("click", () => playlistSearchAction(search, "search_next"));
    search.prev.addEventListener("click", () => playlistSearchAction(search, "search_prev"));
    search.wrapButton.addEventListener("click", () => playlistSearchAction(search, "search_wrap"));
    search.input.addEventListener("keydown", event => {
      if (event.key === "Enter") { event.preventDefault(); playlistSearchAction(search, "search"); }
    });
    updatePlaylistSearchButtons(search);
  }
}

function updatePlaylistListButtons() {
  const enabled = !!selectedPlaylistPath() && !closedMessage;
  for (const action of ["set_slot_current", "set_slot_a", "set_slot_b"]) {
    byId(action).disabled = !selectedPlaylistEntryPath() || !!closedMessage;
  }
  for (const action of ["play_playlist", "remove_playlist"]) { byId(action).disabled = !enabled; }
  byId("clear_current_playlist_slot").disabled = !latest || !latest.playlist_path || !!closedMessage;
  byId("clear_a_playlist_slot").disabled = !latest || !latest.playlist_a || !!closedMessage;
  byId("clear_b_playlist_slot").disabled = !latest || !latest.playlist_b || !!closedMessage;
  byId("swap_current_and_a").disabled = !latest || !(latest.playlist_path || latest.playlist_a) || !!closedMessage;
  byId("swap_current_and_b").disabled = !latest || !(latest.playlist_path || latest.playlist_b) || !!closedMessage;
  byId("swap_a_and_b").disabled = !latest || !(latest.playlist_a || latest.playlist_b) || !!closedMessage;
  byId("append_a_to_showing").disabled = !latest || !latest.playlist_a || !!closedMessage;
}

function renderPlaylists(s) {
  setupPlaylistSearches();
  byId("playing_playlist_name").textContent = s.playing_playlist_name || "no list selected";
  const current = s.playlist_path ? {path: s.playlist_path, name: s.playlist_name} : null;
  for (const [id, slot] of [["current_playlist_name", current], ["playlist_detail_name", current],
                            ["playlist_a_name", s.playlist_a], ["playlist_b_name", s.playlist_b]]) {
    if (playlistEdit && playlistEdit.button.id === id
        && (!slot || slot.path !== playlistEdit.path || slot.name !== playlistEdit.oldName)) {
      finishPlaylistEdit(false);
      localAppMessage = "Playlist changed; rename canceled";
    }
    const button = byId(id);
    button.textContent = slot ? slot.name : "no list selected";
    button.disabled = !slot;
    button.dataset.path = slot ? slot.path : "";
    button.dataset.name = slot ? slot.name : "";
  }
  for (const action of ["play_entry", "remove_entry", "randomize_order", "randomize_new"]) {
    byId(action).textContent = s.button_labels[action];
  }
  for (const action of [...s.playlist_slot_set_controls, "play_playlist", "remove_playlist",
                        ...s.playlist_slot_clear_controls,
                        ...s.playlist_slot_swap_controls, ...s.playlist_slot_append_controls]) {
    byId(action).textContent = s.button_labels[action];
  }
  byId("randomize_order").disabled = !s.playlist_path;
  byId("randomize_new").disabled = !s.playlist_path;
  byId("play_entry").disabled = !s.playlist_path || !s.playlist_file_names.length;
  const filesKey = JSON.stringify([s.playlist_path, s.playlist_revision]);
  if (filesKey !== playlistFilesKey) {
    playlistFilesKey = filesKey;
    playlistFileSelected = null;
    const files = byId("playlist_file_list");
    files.replaceChildren();
    for (const [index, name] of s.playlist_file_names.entries()) {
      const item = document.createElement("button");
      item.className = "browse_entry";
      item.setAttribute("role", "option");
      item.setAttribute("aria-selected", "false");
      item.textContent = name;
      item.addEventListener("click", (event) => {
        if (event.detail > 1) { return; }
        playlistFileSelected = toggleListItem(files, item) ? index : null;
        byId("remove_entry").disabled = playlistFileSelected === null;
      });
      item.addEventListener("dblclick", () => {
        playlistFileSelected = index;
        selectListItem(files, item);
        byId("remove_entry").disabled = false;
        playlistFileAction("play_entry", index);
      });
      files.appendChild(item);
    }
    resetPlaylistSearch(playlistSearches.files);
  }
  byId("remove_entry").disabled = playlistFileSelected === null;
  const key = JSON.stringify(s.playlists);
  if (key === playlistListKey) { updatePlaylistListButtons(); return; }
  playlistListKey = key;
  const list = byId("playlist_list");
  list.replaceChildren();
  if (!s.playlists.length) {
    const empty = document.createElement("div");
    empty.textContent = "no playlists";
    list.appendChild(empty);
  }
  for (const playlist of s.playlists) {
    const item = document.createElement("button");
    item.className = "browse_entry";
    item.setAttribute("role", "option");
    item.setAttribute("aria-selected", "false");
    item.dataset.path = playlist.path;
    item.textContent = playlist.name;
    item.addEventListener("click", () => {
      toggleListItem(list, item);
      updatePlaylistListButtons();
    });
    list.appendChild(item);
  }
  resetPlaylistSearch(playlistSearches.playlists);
  updatePlaylistListButtons();
}
byId("current_playlist").addEventListener("click", () => perform("refresh_playlists"));
byId("current_playlist_detail").addEventListener("click", () => perform("refresh_playlists"));
byId("add_playlist").addEventListener("click", () => perform("add_to_playlist"));
for (const action of ["play_playlist", "remove_playlist"]) {
  byId(action).addEventListener("click", async () => {
    const path = selectedPlaylistPath();
    if (!path || closedMessage) { return; }
    try {
      const response = await fetch("/api/" + action, {
        method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({path})
      });
      const result = await response.json();
      if (!response.ok) { throw new Error(result.error || response.status); }
      if (action === "play_playlist" && !closedMessage) { selectTab("player"); }
    } catch (error) {
      localAppMessage = "Playlist action failed: " + error;
      renderStatusText();
    }
  });
}
for (const action of ["set_slot_current", "set_slot_a", "set_slot_b"]) {
  byId(action).addEventListener("click", async () => {
    const path = selectedPlaylistEntryPath();
    const slot = action.slice("set_slot_".length);
    if (!path || closedMessage) { return; }
    try {
      const response = await fetch("/api/set_playlist_slot", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({slot, path})
      });
      const result = await response.json();
      if (!response.ok) { throw new Error(result.error || response.status); }
    } catch (error) {
      localAppMessage = "Playlist action failed: " + error;
      renderStatusText();
    }
  });
}
for (const action of ["clear_current_playlist_slot", "clear_a_playlist_slot", "clear_b_playlist_slot",
                      "swap_current_and_a", "swap_current_and_b", "swap_a_and_b",
                      "append_a_to_showing"]) {
  byId(action).addEventListener("click", () => perform(action));
}
async function playlistFileAction(action, index) {
  if (!latest || !latest.playlist_path || closedMessage) { return; }
  const endpoints = {
    play_entry: "play_playlist_entry", remove_entry: "remove_playlist_entry",
    randomize_order: "randomize_playlist", randomize_new: "randomize_playlist_new"
  };
  try {
    const response = await fetch("/api/" + endpoints[action], {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({path: latest.playlist_path, revision: latest.playlist_revision, index})
    });
    const result = await response.json();
    if (!response.ok) { throw new Error(result.error || response.status); }
    if (action === "play_entry" && !closedMessage) { selectTab("player"); }
  } catch (error) {
    localAppMessage = "Playlist action failed: " + error;
    renderStatusText();
  }
}
byId("play_entry").addEventListener("click", () => playlistFileAction("play_entry", playlistFileSelected ?? 0));
byId("remove_entry").addEventListener("click", () => playlistFileAction("remove_entry", playlistFileSelected));
for (const action of ["randomize_order", "randomize_new"]) {
  byId(action).addEventListener("click", () => playlistFileAction(action, null));
}
async function finishPlaylistEdit(save) {
  const edit = playlistEdit;
  if (!edit) { return; }
  const name = edit.input.value;
  playlistEdit = null;
  edit.input.remove();
  edit.button.hidden = false;
  if (save && name !== edit.oldName && !closedMessage) {
    if (!name.trim()) {
      localAppMessage = "Playlist name cannot be empty";
      renderStatusText();
      return;
    }
    try {
      const response = await fetch("/api/rename_playlist", {
        method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({path: edit.path, name})
      });
      const result = await response.json();
      if (!response.ok) { throw new Error(result.error || response.status); }
    } catch (error) {
      localAppMessage = "Cannot rename playlist: " + error;
      renderStatusText();
    }
  }
}
for (const id of ["current_playlist_name", "playlist_detail_name", "playlist_a_name", "playlist_b_name"]) {
  byId(id).addEventListener("click", (event) => {
    if (playlistEdit) { finishPlaylistEdit(true); }
    const button = event.currentTarget;
    const input = document.createElement("input");
    input.className = "playlist_name_input";
    input.setAttribute("aria-label", "Playlist name");
    input.value = button.dataset.name;
    playlistEdit = {button, input, path: button.dataset.path, oldName: button.dataset.name};
    button.hidden = true;
    button.after(input);
    input.addEventListener("keydown", (keyEvent) => {
      if (!playlistEdit || playlistEdit.input !== input) { return; }
      if (keyEvent.key === "Enter") { keyEvent.preventDefault(); finishPlaylistEdit(true); }
      if (keyEvent.key === "Escape") { keyEvent.preventDefault(); finishPlaylistEdit(false); }
    });
    input.addEventListener("blur", () => {
      if (playlistEdit && playlistEdit.input === input) { finishPlaylistEdit(true); }
    });
    input.focus();
    input.select();
  });
}

function browseButtons() {
  for (const action of ["home", "select", "media", "playlist"]) {
    const button = byId("browse_" + action);
    if (latest) { button.textContent = latest.button_labels["browse_" + action]; }
    const kind = action === "select" ? "directory" : action;
    button.disabled = !!closedMessage || (action === "home"
      ? browseLocation === null : !browseSelected || browseSelected.kind !== kind);
  }
  const addEnabled = !closedMessage && (
    browseLocation !== null && (!browseSelected || ["directory", "media"].includes(browseSelected.kind))
    || browseLocation === null && browseSelected && browseSelected.kind === "directory"
  ) && (!browseSelected || browseSelected.name !== "..");
  for (const [id, label] of [
    ["browse_add_current", "add_playlist"], ["browse_add_a", "add_to_playlist_a"],
    ["browse_add_b", "add_to_playlist_b"]
  ]) {
    const button = byId(id);
    if (latest) { button.textContent = latest.button_labels[label]; }
    button.disabled = !addEnabled;
  }
  const recursive = byId("browse_recursive");
  if (latest) { recursive.textContent = latest.button_labels.browse_recursive; }
  recursive.disabled = !!closedMessage || browseLocation === null
    && (!browseSelected || browseSelected.kind !== "directory");
  recursive.classList.toggle("active", browseRecursive);
  recursive.setAttribute("aria-pressed", String(browseRecursive));
  for (const [id, kind, label] of [
    ["browse_delete_media", "media", "browse_delete_media"],
    ["browse_delete_playlist", "playlist", "browse_delete_playlist"]
  ]) {
    const button = byId(id);
    if (latest) { button.textContent = latest.button_labels[label]; }
    button.disabled = !!closedMessage || !browseSelected || browseSelected.kind !== kind;
  }
  if (latest) {
    byId("browse_search_start").textContent = latest.button_labels.browse_search;
    byId("browse_search_start_recursive").textContent = latest.button_labels.browse_search_recursive;
    byId("browse_search_next").textContent = latest.button_labels.browse_search_next;
    byId("browse_search_prev").textContent = latest.button_labels.browse_search_prev;
    byId("browse_search_wrap").textContent = latest.button_labels.browse_search_wrap;
  }
  byId("browse_search_next").disabled = !browseSearchMatches.length || !!closedMessage;
  byId("browse_search_prev").disabled = !browseSearchMatches.length || !!closedMessage;
  byId("browse_search_wrap").classList.toggle("active", browseSearchWrap);
  byId("browse_search_wrap").setAttribute("aria-pressed", String(browseSearchWrap));
}

async function browseShow(location, preserveSearch = false) {
  const request = ++browseRequest;
  try {
    const response = await fetch("/api/browse" + (location === null ? "" : "?path=" + encodeURIComponent(location)));
    const result = await response.json();
    if (!response.ok) { throw new Error(result.error || response.status); }
    if (request !== browseRequest || closedMessage) { return; }
    if (!preserveSearch) {
      browseSearchRequest++;
      browseSearchMatches = [];
      browseSearchIndex = -1;
      browseSearchOperation = "";
      browseSearchRoots = [];
    }
    browseLocation = result.location;
    browseSelected = null;
    browseEntries = result.entries;
    byId("browse_location").textContent = browseLocation === null ? "home" : browseLocation;
    byId("browse_error").textContent = "";
    const list = byId("browse_list");
    list.replaceChildren();
    for (const entry of result.entries) {
      const item = document.createElement("button");
      item.className = "browse_entry";
      item.setAttribute("role", "option");
      item.setAttribute("aria-selected", "false");
      item.textContent = entry.name;
      item.addEventListener("click", (event) => {
        if (event.detail > 1) { return; }
        browseSelected = toggleListItem(list, item) ? entry : null;
        browseButtons();
      });
      item.addEventListener("dblclick", () => {
        browseSelected = entry;
        selectListItem(list, item);
        browseButtons();
        if (entry.kind === "directory") { browseAction("select"); }
        else if (entry.kind === "media" || entry.kind === "playlist") { browseAction(entry.kind); }
      });
      list.appendChild(item);
    }

    list.scrollTop = 0;
    list.scrollLeft = 0;
    browseButtons();
  } catch (error) {
    if (request === browseRequest && !closedMessage) { byId("browse_error").textContent = "Cannot browse: " + error; }
  }
}

function clearBrowseSelection() {
  browseSelected = null;
  selectListItem(byId("browse_list"), null);
}

function updateBrowseSearchStatus(operation) {
  browseSearchOperation = operation;
  let message;
  if (operation === "search_recursive") {
    message = "search recursive";
  } else {
    message = (browseSearchRecursive ? "search recursive " : "") + operation.replaceAll("_", " ");
  }
  if (browseSearchWrap) { message += " wrap"; }
  byId("browse_error").textContent = message;
}

async function browseSearchMove(direction) {
  setSearchBusy("file_browse", true);
  try {
    updateBrowseSearchStatus(direction > 0 ? "search_next" : "search_prev");
    const matches = browseSearchMatches;
    if (!matches.length) {
      clearBrowseSelection();
      byId("browse_error").textContent = "no items found";
      browseButtons();
      return;
    }
    let target = browseSearchIndex + direction;
    if (browseSearchWrap) { target = (target + matches.length) % matches.length; }
    if (target < 0 || target >= matches.length) {
      clearBrowseSelection();
      byId("browse_error").textContent = "no items found";
      return;
    }
    const result = matches[target];
    if (browseSearchRecursive && !browseSearchRoots.includes(result.root)) {
      clearBrowseSelection();
      byId("browse_error").textContent = "no items found";
      return;
    }
    if (result.location !== browseLocation) { await browseShow(result.location, true); }
    const list = byId("browse_list");
    const index = browseEntries.findIndex(entry => entry.path === result.path);
    if (index < 0) {
      clearBrowseSelection();
      byId("browse_error").textContent = "no items found";
      return;
    }
    const item = list.children[index];
    browseSearchIndex = target;
    browseSelected = result;
    selectListItem(list, item);
    item.scrollIntoView({block: "nearest"});
    byId("browse_error").textContent = "item found";
    browseButtons();
  } finally {
    setSearchBusy("file_browse", false);
  }
}

async function startBrowseSearch(recursive) {
  const request = ++browseSearchRequest;
  browseSearchRecursive = recursive;
  updateBrowseSearchStatus(recursive ? "search_recursive" : "search");
  setSearchBusy("file_browse", true);
  const terms = byId("browse_search_terms").value;
  try {
    const query = new URLSearchParams({terms, recursive: String(recursive)});
    if (browseLocation !== null) { query.set("path", browseLocation); }
    else if (recursive && browseSelected) { query.set("selected", browseSelected.path); }
    const response = await fetch("/api/browse_search?" + query);
    const result = await response.json();
    if (!response.ok) { throw new Error(result.error || response.status); }
    if (request !== browseSearchRequest || closedMessage) { return; }
    browseSearchMatches = result.results;
    browseSearchRoots = result.roots;
    browseSearchIndex = -1;
    await browseSearchMove(1);
  } catch (error) {
    if (request !== browseSearchRequest || closedMessage) { return; }
    browseSearchMatches = [];
    browseSearchIndex = -1;
    clearBrowseSelection();
    byId("browse_error").textContent = "Cannot search: " + error;
    browseButtons();
  } finally {
    setSearchBusy("file_browse", false);
  }
}

async function browseAction(action) {
  if (closedMessage) { return; }
  if (action === "home") { await browseShow(null); return; }
  if (action === "recursive") {
    browseRecursive = !browseRecursive;
    browseButtons();
    return;
  }
  if (["add_current", "add_a", "add_b"].includes(action)) {
    try {
      const response = await fetch("/api/add_from_browse", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          location: browseLocation, selected: browseSelected ? browseSelected.path : null,
          recursive: browseRecursive,
          target: action === "add_current" ? "current" : action === "add_a" ? "a" : "b"
        })
      });
      const result = await response.json();
      if (!response.ok) { throw new Error(result.error || response.status); }
      if (!closedMessage) { byId("browse_error").textContent = ""; }
    } catch (error) {
      if (!closedMessage) { byId("browse_error").textContent = "Cannot add to playlist: " + error; }
    }
    return;
  }
  const entry = browseSelected;
  if (!entry) { return; }
  if (action === "delete_media" || action === "delete_playlist") {
    const kind = action === "delete_media" ? "media" : "playlist";
    if (entry.kind !== kind) { return; }
    try {
      const response = await fetch("/api/delete_from_browse", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({location: browseLocation, path: entry.path, kind})
      });
      const result = await response.json();
      if (!response.ok) { throw new Error(result.error || response.status); }
      await browseShow(browseLocation);
    } catch (error) {
      if (!closedMessage) { byId("browse_error").textContent = "Cannot delete: " + error; }
    }
    return;
  }
  if (action === "select" && entry.kind === "directory") { await browseShow(entry.path); return; }
  if (entry.kind !== action || !["media", "playlist"].includes(action)) { return; }
  try {
    const response = await fetch("/api/open_" + action, {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({path: entry.path})
    });
    const result = await response.json();
    if (!response.ok) { throw new Error(result.error || response.status); }
    if (!closedMessage) { selectTab(action === "media" ? "player" : "playlist"); }
  } catch (error) {
    if (!closedMessage) { byId("browse_error").textContent = "Cannot open: " + error; }
  }
}
for (const action of ["home", "select", "media", "playlist"]) {
  byId("browse_" + action).addEventListener("click", () => browseAction(action));
}
for (const action of ["add_current", "add_a", "add_b", "recursive"]) {
  byId("browse_" + action).addEventListener("click", () => browseAction(action));
}
for (const action of ["delete_media", "delete_playlist"]) {
  byId("browse_" + action).addEventListener("click", () => browseAction(action));
}
byId("browse_search_start").addEventListener("click", () => startBrowseSearch(false));
byId("browse_search_start_recursive").addEventListener("click", () => startBrowseSearch(true));
byId("browse_search_next").addEventListener("click", () => browseSearchMove(1));
byId("browse_search_prev").addEventListener("click", () => browseSearchMove(-1));
byId("browse_search_wrap").addEventListener("click", () => {
  browseSearchWrap = !browseSearchWrap;
  browseButtons();
  if (browseSearchOperation) { updateBrowseSearchStatus(browseSearchOperation); }
});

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

function renderRecordSources(s) {
  const sources = byId("record_sources");
  renderButtons(sources, s.record_source_controls, s.button_labels, perform, 0);
  for (const button of sources.children) {
    const active = button.dataset.action === "select_record_" + s.record_source;
    button.classList.toggle("active", active);
    button.setAttribute("aria-pressed", String(active));
  }
  const controls = byId("record_controls");
  renderButtons(controls, s.record_controls, s.button_labels, perform, 0);
  const active = {recording: "record", paused: "pause_recording", stopped: "stop_recording"}[s.record_state];
  for (const button of controls.children) {
    const action = button.dataset.action;
    button.classList.toggle("active", action === active);
    button.disabled = !(
      (action === "record" && ["stopped", "paused"].includes(s.record_state))
      || (action === "pause_recording" && s.record_state === "recording")
      || (action === "stop_recording" && s.record_state !== "stopped")
    );
  }
  byId("record_path").textContent = s.record_path === dismissedRecordPath ? "" : s.record_path;
  const completion = byId("record_completion");
  renderButtons(completion, s.record_completion_controls, s.button_labels, () => {
    dismissedRecordPath = latest.record_path;
    byId("record_path").textContent = "";
    perform("done_recording");
    selectTab("player");
  }, 0);
  for (const button of completion.children) {
    button.disabled = !(s.record_successful && s.record_state === "stopped");
  }
}

function renderXPlayers(s) {
  const container = byId("xplayer_controls");
  const key = s.xplayer_controls.join(",");
  if (container.dataset.actions !== key) {
    container.dataset.actions = key;
    container.dataset.scan = "";
    container.replaceChildren();
    for (const action of s.xplayer_controls) {
      const row = document.createElement("div");
      row.className = "xplayer_row";
      row.dataset.kind = "row";
      const button = document.createElement("button");
      button.dataset.action = action;
      button.textContent = s.button_labels[action];
      button.addEventListener("click", () => perform(action));
      const status = document.createElement("span");
      status.dataset.player = action.slice("select_".length);
      row.append(button, status);
      container.appendChild(row);
    }
  }
  for (const row of container.children) {
    if (row.dataset.kind !== "row") { continue; }
    const button = row.children[0];
    const status = row.children[1];
    button.classList.toggle("active", button.dataset.action === "select_" + s.xplayer_selected);
    button.setAttribute(
      "aria-pressed", String(button.dataset.action === "select_" + s.xplayer_selected),
    );
    status.textContent = s[status.dataset.player + "_availability"];
  }
  if (!container.dataset.scan) {
    container.dataset.scan = "true";
    const scan = document.createElement("button");
    scan.id = "xplayer_scan";
    scan.textContent = s.button_labels.scan_xplayers;
    scan.addEventListener("click", () => perform("scan_xplayers"));
    container.prepend(scan);
  }
  let transport = byId("xplayer_transport");
  if (!transport) {
    transport = document.createElement("div");
    transport.id = "xplayer_transport";
    transport.className = "player_button_row";
    for (const action of s.xplayer_control_actions) {
      const button = document.createElement("button");
      button.dataset.action = action;
      button.textContent = s.button_labels[action];
      button.addEventListener("click", () => perform(action));
      transport.appendChild(button);
    }
    container.appendChild(transport);
  }
  const available = s.xplayer_selected
    && s[s.xplayer_selected + "_availability"] === "available";
  for (const button of transport.children) {
    const active = (button.dataset.action === "xplayer_play" && s.xplayer_playback_state === "playing")
      || (button.dataset.action === "xplayer_pause" && s.xplayer_playback_state === "paused");
    button.classList.toggle("active", active);
    button.disabled = !available || button.dataset.action === "xplayer_stop"
      || (button.dataset.action === "xplayer_play" && s.xplayer_playback_state !== "paused")
      || (button.dataset.action === "xplayer_pause" && s.xplayer_playback_state !== "playing")
      || (button.dataset.action === "xplayer_record" && (
        s.xplayer_selected !== "xplayer1" || s.record_state !== "stopped"
        || s.xplayer_input_active
      ));
  }
  byId("xplayer_window_state").textContent =
    "state: " + (s.xplayer_selected === "xplayer1" ? s.xplayer1_state : "unknown");
  byId("xplayer_search_text").disabled = !s.xplayer_search_available || !!closedMessage;
  byId("xplayer_recorded_path").value = s.xplayer_recorded_path;
  const trimReady = !!(s.xplayer_recorded_path && s.xplayer_waveforms.length && !s.xplayer_trim_busy);
  byId("xplayer_trim_play").disabled = !trimReady;
  for (const [action, amount] of [
    ["xplayer_left_trim_1", s.xplayer_left_trim_seconds],
    ["xplayer_right_trim_1", s.xplayer_right_trim_seconds],
    ["xplayer_left_trim_2", s.xplayer_left_trim_2_seconds],
    ["xplayer_right_trim_2", s.xplayer_right_trim_2_seconds],
  ]) {
    byId(action).disabled = !trimReady || amount === null || amount <= 0
      || amount >= s.xplayer_record_duration_seconds;
  }
  for (const [index, id] of ["xplayer_waveform_first", "xplayer_waveform_last"].entries()) {
    const canvas = byId(id);
    const context = canvas.getContext("2d");
    context.clearRect(0, 0, canvas.width, canvas.height);
    context.fillStyle = getComputedStyle(canvas).getPropertyValue("--timeline").trim();
    for (const [x, amplitude] of (s.xplayer_waveforms[index] || []).entries()) {
      const height = amplitude * 31;
      context.fillRect(x, 32 - height, 1, Math.max(1, height * 2));
    }
    const amounts = index === 0 ?
      [s.xplayer_left_trim_seconds, s.xplayer_left_trim_2_seconds] :
      [s.xplayer_right_trim_seconds, s.xplayer_right_trim_2_seconds];
    for (const amount of amounts) {
      if (s.xplayer_waveforms[index] && amount !== null && s.xplayer_waveform_seconds > 0) {
        const seconds = index === 0 ? amount :
          Math.min(s.xplayer_record_duration_seconds, s.xplayer_waveform_seconds) - amount;
        const x = Math.max(0, Math.min(127, Math.round(seconds / s.xplayer_waveform_seconds * 128)));
        context.fillStyle = "#ff0000";
        context.fillRect(x, 0, 1, 64);
      }
    }
  }
  if (s.xplayer_search_clear_revision !== xplayerSearchClearRevision) {
    xplayerSearchClearRevision = s.xplayer_search_clear_revision;
    byId("xplayer_search_text").value = "";
  }
  byId("xplayer_preview").src = s.xplayer_preview_data_url;
  byId("xplayer_preview").hidden = !s.xplayer_preview_data_url;
}

for (const action of [
  "xplayer_trim_play", "xplayer_left_trim_1", "xplayer_left_trim_2", "xplayer_right_trim_2", "xplayer_right_trim_1",
]) {
  byId(action).addEventListener("click", () => perform(action));
}

byId("xplayer_search_text").addEventListener("keydown", async (event) => {
  if (event.key !== "Enter" || event.currentTarget.disabled) { return; }
  event.preventDefault();
  try {
    const response = await fetch("/api/xplayer_search", {
      method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({text: event.currentTarget.value})
    });
    if (!response.ok) { throw new Error(response.status); }
  } catch (error) {
    localAppMessage = "XPlayer search failed: " + error;
    renderStatusText();
  }
});

function render(s) {
  if (closedMessage) { return; }
  latest = s;
  timelineAnchorMilliseconds = performance.now();
  drawTimeline();
  if (s.state === "playing" && timelineFrame === null) {
    timelineFrame = requestAnimationFrame(animateTimeline);
  } else if (s.state !== "playing" && timelineFrame !== null) {
    cancelAnimationFrame(timelineFrame);
    timelineFrame = null;
  }
  localAppMessage = "";
  byId("app_name").textContent = s.app_name;
  byId("media_name").textContent = s.display_media_name;
  byId("media_path").textContent = s.display_media_path;
  byId("player_playlist").textContent = s.playlist_status_text;
  byId("player_playlist").classList.toggle("active", s.playlist_playback_active);
  byId("version_text").textContent = s.version_text;
  const webUrl = byId("web_url");
  const currentWebUrl = s.web_url ? window.location.origin + "/" : "";
  if (webUrl.getAttribute("href") !== currentWebUrl) {
    webUrl.href = currentWebUrl;
    webUrl.textContent = currentWebUrl;
  }
  webUrl.hidden = !currentWebUrl;
  const copyUrl = byId("copy_url");
  copyUrl.hidden = !currentWebUrl;
  if (copyFeedbackTimer === null) { copyUrl.textContent = s.button_labels.copy_url; }
  renderButtons(byId("interface_controls"), s.interface_controls, s.button_labels, interfaceAction, 2);
  renderTabs(s);
  renderRecordSources(s);
  renderXPlayers(s);
  renderAuth(s.auth);
  renderPlaylists(s);
  byId("add_playlist").textContent = s.button_labels.add_playlist;
  browseButtons();
  const controls = byId("controls");
  renderButtons(controls, [
    ...s.controls.filter(action => !["back_10_seconds", "forward_10_seconds"].includes(action)),
    ...Object.keys(s.toggles)
  ], s.button_labels, perform, 0);
  for (const button of controls.children) {
    button.classList.toggle("active", button.dataset.action === s.active_control);
  }
  for (const button of controls.children) {
    if (!(button.dataset.action in s.toggles)) { continue; }
    const active = s.toggles[button.dataset.action];
    button.classList.toggle("active", active);
    button.setAttribute("aria-pressed", String(active));
  }
  const navigation = byId("playback_navigation");
  renderButtons(navigation, [
    ...s.navigation_controls, "back_10_seconds", "forward_10_seconds"
  ], s.button_labels, perform, 0);
  for (const button of navigation.children) {
    if (button.dataset.action === "prev") {
      button.disabled = !s.playlist_previous_available;
    } else if (button.dataset.action === "next") {
      button.disabled = !s.playlist_next_available;
    }
  }
  renderButtons(byId("playlist_controls"), s.playlist_slot_add_controls,
    s.button_labels, perform, 1);
  syncAudio(s);
  renderStatusText();
}

function renderAuth(auth) {
  if (!auth) { return; }
  const password = byId("auth_password");
  if (document.activeElement !== password) { password.value = auth.password; }
  const enforcing = byId("auth_enforcing");
  enforcing.classList.toggle("active", auth.enforcing);
  enforcing.setAttribute("aria-pressed", String(auth.enforcing));
  for (const [id, values] of [["auth_local", auth.local_macs], ["auth_allowed", auth.allowed_macs],
                              ["auth_active", auth.active_macs]]) {
    const list = byId(id);
    const selection = list.value;
    if (JSON.stringify(Array.from(list.options, option => option.value)) !== JSON.stringify(values)) {
      list.replaceChildren(...values.map(value => {
        const option = document.createElement("option");
        option.value = value;
        option.textContent = value;
        return option;
      }));
      list.value = selection;
    }
  }
  byId("auth_remove").disabled = !byId("auth_allowed").value;
  byId("auth_add").disabled = !byId("auth_active").value;
  byId("auth_unknown").textContent = auth.unknown_ips.length
    ? "active clients with unknown MAC: " + auth.unknown_ips.join(", ") : "";
}

async function updateAuth(value) {
  try {
    const response = await fetch("/api/auth", {
      method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(value)
    });
    const result = await response.json();
    if (!response.ok) { throw new Error(result.error || response.status); }
    byId("auth_error").textContent = "";
  } catch (error) {
    byId("auth_error").textContent = "Cannot update authentication: " + error;
  }
}
byId("auth_password").addEventListener("change", event => updateAuth({password: event.target.value}));
byId("auth_password").addEventListener("keydown", event => {
  if (event.key === "Enter") { event.target.blur(); }
});
byId("auth_enforcing").addEventListener("click", () => updateAuth({enforcing: !latest.auth.enforcing}));
byId("auth_allowed").addEventListener("change", () => renderAuth(latest.auth));
byId("auth_active").addEventListener("change", () => renderAuth(latest.auth));
byId("auth_remove").addEventListener("click", () => updateAuth({remove: byId("auth_allowed").value}));
byId("auth_add").addEventListener("click", () => updateAuth({add: byId("auth_active").value}));

// The server owns the playback clock; this browser's audio follows it.
function syncAudio(s) {
  const mediaChanged = s.media_url !== loadedMediaUrl;
  if (mediaChanged) {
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
  if (mediaChanged || audioSeekRevision !== s.seek_revision || (audio.ended && s.state === "playing")
      || Math.abs(audio.currentTime - s.position_seconds) > SYNC_TOLERANCE_SECONDS) {
    audio.currentTime = s.position_seconds;
  }
  audioSeekRevision = s.seek_revision;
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

audio.addEventListener("ended", async () => {
  if (!audio.ended || !latest || closedMessage || latest.state !== "playing" || latest.duration_seconds !== null
      || latest.media_url !== loadedMediaUrl) { return; }
  try {
    const response = await fetch("/api/media_finished", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({media_id: latest.media_id})
    });
    if (!response.ok) { throw new Error(response.status); }
  } catch (error) {
    localAppMessage = "Cannot report media end: " + error;
    renderStatusText();
  }
});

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
  if (timelineFrame !== null) {
    cancelAnimationFrame(timelineFrame);
    timelineFrame = null;
  }
  finishPlaylistEdit(false);
  events.close();
  audio.pause();
  audio.removeAttribute("src");
  audio.load();
  for (const button of document.querySelectorAll("button")) { button.disabled = true; }
  renderStatusText();
  if (typeof window.close === "function") { window.close(); }
}

function interfaceAction(action) {
  if (action === "quit") {
    closeInterface("this web interface is closed \\u2014 reload the page to reconnect");
  } else {
    perform(action);  // the server answers by closing every interface
  }
}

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
    if (!ok) { localAppMessage = "copy failed \u2014 the browser keeps its clipboard closed"; }
    renderStatusText();
    clearTimeout(copyFeedbackTimer);
    copyFeedbackTimer = setTimeout(() => {
      copyFeedbackTimer = null;
      copyUrl.textContent = latest.button_labels.copy_url;
      if (localAppMessage.startsWith("copy failed")) { localAppMessage = ""; }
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
  if (!closedMessage) {
    localAppMessage = "disconnected \\u2014 reconnecting";
    renderStatusText();
  }
};
</script>
</body>
</html>
"""

# The shared dark mode colors become CSS custom properties, such as var(--text).
WEB_PAGE = WEB_PAGE.replace("/*COLORS*/", " ".join(f"--{name}: {color};" for name, color in COLORS.items()))
WEB_PAGE = WEB_PAGE.replace("/*COPIED_FEEDBACK_MILLISECONDS*/", str(COPIED_FEEDBACK_MILLISECONDS))
