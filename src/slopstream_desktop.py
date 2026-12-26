"""The DesktopUI thread: the local Tk desktop interface."""

from __future__ import annotations

import math
import queue
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import tkinter as tk

from slopstream_browse import BrowseEntry, FileBrowser
from slopstream_auth import AuthManager
from slopstream_common import (
    APP_IMAGE_NAME,
    APP_NAME,
    BUTTON_LABELS,
    COLORS,
    CONTROL_ACTIONS,
    NAVIGATION_ACTIONS,
    PLAYLIST_SLOT_ADD_ACTIONS,
    PLAYLIST_SLOT_APPEND_ACTIONS,
    PLAYLIST_SLOT_CLEAR_ACTIONS,
    PLAYLIST_SLOT_SET_ACTIONS,
    PLAYLIST_SLOT_SWAP_ACTIONS,
    RECORD_ACTIONS,
    RECORD_COMPLETION_ACTIONS,
    RECORD_SOURCE_ACTIONS,
    COPIED_FEEDBACK_MILLISECONDS,
    INTERFACE_ACTIONS,
    STATE_PLAYING,
    TAB_LABELS,
    TABS,
    TOGGLE_ACTIONS,
    XPLAYER_ACTIONS,
    XPLAYER_CONTROL_ACTIONS,
    XPLAYER_SCAN_ACTION,
    XPLAYER_TRIM_ACTIONS,
    PlayerStatus,
    find_app_image,
    log,
)
from slopstream_control import ControlCenter
from slopstream_version import __version__
from slopstream_volume import DesktopVolume
from utils_os import TkWaker

IMAGE_RESIZE_DELAY_MILLISECONDS = 100  # milliseconds a window size must hold before the image is rescaled
TIMELINE_UPDATE_MILLISECONDS = 100
# X11 has three clipboards; the copy button fills every one of them.
X11_SELECTIONS = ("CLIPBOARD", "PRIMARY", "SECONDARY")


class DesktopUI:
    """Local Tk desktop interface. Must be created and run on one thread (the main thread).

    While it runs, media audio and video play on the local desktop.
    Status changes arrive on the control thread; they wake Tk through the
    platform TkWaker (a pipe on Linux, a Tk virtual event on Windows), so no
    Tk widget call is ever made from another thread.
    """

    def __init__(
        self, control: ControlCenter, width_pixels: int, height_pixels: int, browser: FileBrowser | None = None,
        *, auth: AuthManager | None = None,
    ) -> None:
        import tkinter as tk
        import tkinter.font as tkfont

        self._tk = tk
        self._control = control
        self._auth = auth
        self._auth_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="AuthSettings") if auth else None
        self._browser = browser if browser is not None else FileBrowser([])
        self._quit_requested = threading.Event()
        self._root = tk.Tk(className=APP_NAME)
        self._root.title(APP_NAME)
        self._root.geometry(f"{width_pixels}x{height_pixels}")
        self._root.protocol("WM_DELETE_WINDOW", self._root.quit)
        self._root.configure(background=COLORS["background"])
        # Dark mode for every widget created below.
        for option, color in (
            ("*Background", COLORS["background"]),
            ("*Foreground", COLORS["text"]),
            ("*Button.Background", COLORS["button_background"]),
            ("*Button.activeBackground", COLORS["button_hover_background"]),
            ("*Button.activeForeground", COLORS["text"]),
            ("*Button.disabledForeground", COLORS["disabled_text"]),
            ("*Button.highlightBackground", COLORS["background"]),
            ("*Button.highlightColor", COLORS["button_border"]),
        ):
            self._root.option_add(option, color)

        self._waker = TkWaker(self._root, tk, self._on_wake)

        base_font = tkfont.nametofont("TkDefaultFont")
        title_font = base_font.copy()
        title_font.configure(size=max(base_font.cget("size") * 2, 18), weight="bold")
        name_font = base_font.copy()
        name_font.configure(size=max(int(base_font.cget("size") * 1.4), 13), weight="bold")
        self._fonts = (title_font, name_font)

        frame = tk.Frame(self._root, padx=12, pady=8)
        frame.pack(fill=tk.BOTH, expand=True)
        frame.columnconfigure(0, weight=1)

        self._buttons: dict[str, object] = {}  # every button, by action name
        header = tk.Frame(frame)
        header.grid(row=0, column=0, sticky="ew")
        self._app_label = tk.Label(header, text=APP_NAME, font=title_font)
        self._app_label.pack(side=tk.LEFT)
        self._spinner_canvas = tk.Canvas(
            header, width=38, height=38, background=COLORS["background"],
            highlightthickness=0, borderwidth=0,
        )
        self._pointer_canvas = tk.Canvas(
            header, width=38, height=38, background=COLORS["background"],
            highlightthickness=0, borderwidth=0,
        )
        self._spinner_job: str | None = None
        self._spinner_angle = 0.0
        self._xplayer_input_active = False
        self._busy_search_tabs: set[str] = set()
        self._playlist_duration_calculating = False
        self._browse_search_results: queue.Queue = queue.Queue()
        self._browse_search_generation = 0
        self._browse_search_roots: set[str] = set()
        interface_commands = {
            "quit": self._root.quit,  # closes only this desktop interface
            "quit_all": lambda: self._control.quit_all("desktop"),
        }
        # Packed from the right edge, so reverse to keep INTERFACE_ACTIONS order left to right.
        for action in reversed(INTERFACE_ACTIONS):
            button = tk.Button(header, text=BUTTON_LABELS[action], command=interface_commands[action])
            button.pack(side=tk.RIGHT, padx=(6, 0))
            self._buttons[action] = button
        link_font = base_font.copy()
        link_font.configure(underline=True)
        self._fonts += (link_font,)
        self._web_url = ""
        self._web_url_label = tk.Label(header, font=link_font, foreground=COLORS["link"], cursor="hand2")
        self._web_url_label.bind("<Button-1>", lambda event: self._open_web_interface())
        # Not in self._buttons: it is not a control, so it never takes the active highlight.
        self._copy_button = tk.Button(header, text=BUTTON_LABELS["copy_url"], command=self._copy_web_url)
        self._copy_feedback_job: str | None = None

        # One tab button per tab; each selects the page shown inside the outlined panel.
        tab_bar = tk.Frame(frame)
        tab_bar.grid(row=1, column=0, sticky="w", pady=(8, 0))
        self._tab_buttons: dict[str, object] = {}
        for tab in TABS:
            button = tk.Button(tab_bar, text=TAB_LABELS[tab], command=lambda t=tab: self._select_tab(t))
            button.pack(side=tk.LEFT, padx=(0, 4))
            self._tab_buttons[tab] = button
        border = COLORS["button_border"]
        panel = tk.Frame(frame, padx=8, pady=8, highlightthickness=1, highlightbackground=border, highlightcolor=border)
        panel.grid(row=2, column=0, sticky="nsew")
        frame.rowconfigure(2, weight=1)
        panel.rowconfigure(0, weight=1)
        panel.columnconfigure(0, weight=1)
        # Every page fills the panel; the selected one is raised above the others.
        self._tab_pages: dict[str, object] = {}
        for tab in TABS:
            page = tk.Frame(panel)
            page.grid(row=0, column=0, sticky="nsew")
            page.columnconfigure(0, weight=1)
            page.rowconfigure(0, weight=1)
            self._tab_pages[tab] = page

        # The player image takes the space left over, pushing the lines below it to the bottom.
        self._image_source = self._load_app_image()
        self._image_labels: dict[object, object] = {}  # image area -> the label showing the image in it
        self._image_area_sizes_pixels: dict[object, tuple[int, int]] = {}
        self._image_photos: dict[tuple[int, int], object] = {}  # Tk images by size, kept alive while shown
        self._image_resize_job: str | None = None
        player_page = self._tab_pages["player"]
        visuals = tk.Frame(player_page)
        visuals.grid(row=0, column=0, sticky="nsew")
        visuals.columnconfigure(0, weight=1)
        visuals.rowconfigure(0, weight=1, minsize=52)
        image_area = tk.Frame(visuals, width=1, height=1)
        image_area.grid(row=0, column=0, sticky="nsew")
        image_area.pack_propagate(False)  # sized by the page, not by the image inside it
        image_label = tk.Label(image_area)
        image_label.place(relx=0.5, rely=0.5, anchor="center")
        self._image_labels[image_area] = image_label
        if self._image_source is not None:
            image_area.bind("<Configure>", lambda event, area=image_area: self._on_image_area_configure(area, event))

        self._volume_percent: int | None = None
        self._volume_generation = 0
        self._volume_lock = threading.Lock()
        self._volume_update: tuple[int | None, str, int] | None = None
        self._volume_canvas = tk.Canvas(
            visuals, width=52, background=COLORS["background"], highlightthickness=0, borderwidth=0, takefocus=True,
        )
        self._volume_canvas.grid(row=0, column=1, sticky="ns")
        self._volume_canvas.bind("<Configure>", lambda _: self._draw_volume())
        self._volume_canvas.bind("<Button-1>", self._volume_drag)
        self._volume_canvas.bind("<B1-Motion>", self._volume_drag)
        self._volume_canvas.bind("<Up>", lambda _: self._change_volume(1))
        self._volume_canvas.bind("<Down>", lambda _: self._change_volume(-1))
        self._volume_message = tk.Label(visuals, text="Loading volume...", wraplength=180)
        self._volume_message.grid(row=1, column=1)

        def make_timeline(row: int, color: str) -> tuple[tk.Frame, tk.Label, tk.Label, tk.Canvas, tk.Label]:
            frame = tk.Frame(player_page)
            frame.grid(row=row, column=0, sticky="ew", pady=(6, 0))
            frame.columnconfigure(1, weight=1)
            width_label = tk.Label(frame, foreground=COLORS["background"])
            width_label.grid(row=0, column=0, padx=(0, 6))
            elapsed_label = tk.Label(frame, foreground=color, anchor="e")
            elapsed_label.grid(row=0, column=0, sticky="e", padx=(0, 6))
            canvas = tk.Canvas(frame, height=36, background=COLORS["background"], highlightthickness=0, borderwidth=0)
            canvas.grid(row=0, column=1, sticky="ew")
            duration_label = tk.Label(frame, foreground=color)
            duration_label.grid(row=0, column=2, sticky="w", padx=(6, 0))
            canvas.bind("<Configure>", lambda _: self._draw_timeline())
            return frame, width_label, elapsed_label, canvas, duration_label

        (self._timeline_frame, self._timeline_elapsed_width, self._timeline_elapsed,
         self._timeline_canvas, self._timeline_duration) = make_timeline(1, COLORS["timeline"])
        (self._playlist_timeline_frame, self._playlist_timeline_elapsed_width, self._playlist_timeline_elapsed,
         self._playlist_timeline_canvas, self._playlist_timeline_duration) = make_timeline(
             2, COLORS["playlist_timeline"])
        self._timeline_drag_state: tuple[str, float, float, int, int] | None = None
        for canvas, kind in ((self._timeline_canvas, "media"), (self._playlist_timeline_canvas, "playlist")):
            canvas.bind("<Button-1>", lambda event, name=kind: self._timeline_drag_start(name, event))
            canvas.bind("<B1-Motion>", self._timeline_drag_move)
            canvas.bind("<ButtonRelease-1>", self._timeline_drag_end)
        self._playlist_timeline_frame.grid_remove()
        self._timeline_status = PlayerStatus()
        self._timeline_job: str | None = None
        self._base_font = base_font
        self._name_font = name_font
        self._name_label = tk.Label(player_page, font=self._name_font, anchor="w", justify="left")
        self._name_label.grid(row=3, column=0, sticky="ew", pady=(8, 0))
        self._path_label = tk.Label(player_page, anchor="w", justify="left")
        self._path_label.grid(row=4, column=0, sticky="ew")

        controls = tk.Frame(player_page)
        controls.grid(row=5, column=0, sticky="w", pady=(10, 0))
        for action in ("play", "pause", "stop", *TOGGLE_ACTIONS):
            button = tk.Button(
                controls, text=BUTTON_LABELS[action], width=9, command=lambda a=action: self._control.perform(a)
            )
            button.pack(side=tk.LEFT, padx=(0, 6))
            self._buttons[action] = button

        navigation = tk.Frame(player_page)
        navigation.grid(row=6, column=0, sticky="w", pady=(6, 0))
        for action in (*NAVIGATION_ACTIONS, "back_10_seconds", "forward_10_seconds"):
            button = tk.Button(
                navigation, text=BUTTON_LABELS[action], width=9, command=lambda a=action: self._control.perform(a)
            )
            button.pack(side=tk.LEFT, padx=(0, 6))
            self._buttons[action] = button

        playlist_controls = tk.Frame(player_page)
        playlist_controls.grid(row=7, column=0, sticky="w", pady=(6, 0))
        self._add_to_playlist_button = tk.Button(
            playlist_controls, text=BUTTON_LABELS["add_playlist"], command=self._control.add_to_playlist
        )
        self._add_to_playlist_button.pack(side=tk.LEFT, padx=(0, 6))
        for action in PLAYLIST_SLOT_ADD_ACTIONS:
            button = tk.Button(
                playlist_controls, text=BUTTON_LABELS[action], command=lambda a=action: self._control.perform(a)
            )
            button.pack(side=tk.LEFT, padx=(0, 6))
            self._buttons[action] = button

        self._player_playlist_label = tk.Label(player_page, anchor="w", justify="left")
        self._player_playlist_label.grid(row=8, column=0, sticky="ew", pady=(10, 0))
        self._status_label = tk.Label(player_page, anchor="w", justify="left")
        self._status_label.grid(row=9, column=0, sticky="ew", pady=(10, 0))

        detail_page = self._tab_pages["playlist"]
        detail_page.rowconfigure(0, weight=0)
        detail_page.rowconfigure(1, weight=1)
        detail_header = tk.Frame(detail_page)
        detail_header.grid(row=0, column=0, sticky="ew")
        tk.Button(
            detail_header, text="showing playlist", width=16, relief=tk.SUNKEN,
            background=COLORS["button_active_background"], command=self._control.refresh_playlists,
        ).pack(side=tk.LEFT)
        self._playlist_detail_name = tk.Label(detail_header, text="no list selected", anchor="w")
        self._playlist_detail_name.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(8, 0))
        self._playlist_detail_name.bind(
            "<Button-1>", lambda event: self._edit_playlist_name("current", self._playlist_detail_name)
        )
        detail_list_frame = tk.Frame(detail_page)
        detail_list_frame.grid(row=1, column=0, sticky="nsew", pady=(8, 0))
        detail_list_frame.rowconfigure(0, weight=1)
        detail_list_frame.columnconfigure(0, weight=1)
        self._playlist_file_list = tk.Listbox(
            detail_list_frame, exportselection=False, background=COLORS["background"], foreground=COLORS["text"],
            selectbackground=COLORS["button_active_background"], selectforeground=COLORS["text"],
        )
        self._playlist_file_list.grid(row=0, column=0, sticky="nsew")
        detail_scroll = tk.Scrollbar(detail_list_frame, orient=tk.VERTICAL, command=self._playlist_file_list.yview)
        detail_scroll.grid(row=0, column=1, sticky="ns")
        self._playlist_file_list.configure(yscrollcommand=detail_scroll.set)
        self._playlist_files_key: tuple[str, tuple[str, ...], str] | None = None
        self._playlist_file_list.bind("<<ListboxSelect>>", self._playlist_file_selected)
        self._playlist_file_list.bind("<Button-1>", self._toggle_selected_list_item)
        self._playlist_file_list.bind("<Double-Button-1>", self._playlist_file_double_click)
        detail_actions = tk.Frame(detail_page)
        detail_actions.grid(row=2, column=0, sticky="w", pady=(6, 0))
        self._playlist_detail_buttons: dict[str, object] = {}
        for action in ("play_entry", "remove_entry", "randomize_order", "randomize_new"):
            button = tk.Button(detail_actions, text=BUTTON_LABELS[action], state=tk.DISABLED,
                               command=lambda a=action: self._playlist_file_action(a))
            button.pack(side=tk.LEFT, padx=(0, 6))
            self._playlist_detail_buttons[action] = button
        self._playlist_searches: dict[str, dict[str, object]] = {}
        self._make_playlist_search("files", detail_page, 3, self._playlist_file_list)

        playlist_page = self._tab_pages["playlists"]
        playlist_page.rowconfigure(0, weight=0)
        playlist_page.rowconfigure(4, weight=1)
        self._playlist_name_label = None
        self._playlist_slot_labels: dict[str, tk.Label] = {}
        self._playlist_editor: tk.Entry | None = None
        self._playlist_edit_slot = ""
        self._playlist_edit_value: tuple[str, str] | None = None
        tk.Button(
            playlist_page, text="playing playlist", width=16, state=tk.DISABLED,
        ).grid(row=0, column=0, sticky="w")
        self._playing_playlist_label = tk.Label(
            playlist_page, text="no list selected", anchor="w",
        )
        self._playing_playlist_label.grid(row=0, column=1, sticky="ew")
        for row, name in enumerate(("showing playlist", "A playlist", "B playlist")):
            row += 1
            button = tk.Button(playlist_page, text=name, width=16)
            button.grid(row=row, column=0, sticky="w")
            value = tk.Label(playlist_page, text="no list selected", anchor="w")
            value.grid(row=row, column=1, sticky="ew")
            slot = ("current", "a", "b")[row - 1]
            value.bind("<Button-1>", lambda event, slot=slot, label=value: self._edit_playlist_name(slot, label))
            self._playlist_slot_labels[slot] = value
            if row == 1:
                button.configure(
                    relief=tk.SUNKEN, background=COLORS["button_active_background"],
                    command=self._control.refresh_playlists,
                )
                self._playlist_name_label = value
            else:
                button.configure(state=tk.DISABLED)
        playlist_page.columnconfigure(0, weight=0)
        playlist_page.columnconfigure(1, weight=1)
        playlist_list_frame = tk.Frame(playlist_page)
        playlist_list_frame.grid(row=4, column=0, columnspan=2, sticky="nsew", pady=(8, 0))
        playlist_list_frame.rowconfigure(0, weight=1)
        playlist_list_frame.columnconfigure(0, weight=1)
        self._playlist_list = tk.Listbox(
            playlist_list_frame, exportselection=False, background=COLORS["background"], foreground=COLORS["text"],
            selectbackground=COLORS["button_active_background"], selectforeground=COLORS["text"],
        )
        self._playlist_list.grid(row=0, column=0, sticky="nsew")
        playlist_scroll = tk.Scrollbar(playlist_list_frame, orient=tk.VERTICAL, command=self._playlist_list.yview)
        playlist_scroll.grid(row=0, column=1, sticky="ns")
        self._playlist_list.configure(yscrollcommand=playlist_scroll.set)
        self._playlist_entries: tuple[tuple[str, str], ...] | None = None
        self._playlist_list.bind("<<ListboxSelect>>", self._playlist_selected)
        self._playlist_list.bind("<Button-1>", self._toggle_selected_list_item)
        playlist_actions = tk.Frame(playlist_page)
        playlist_actions.grid(row=5, column=0, columnspan=2, sticky="w", pady=(6, 0))
        self._playlist_list_buttons: dict[str, object] = {}
        for action in (*PLAYLIST_SLOT_SET_ACTIONS, "play_playlist", "remove_playlist"):
            button = tk.Button(playlist_actions, text=BUTTON_LABELS[action], state=tk.DISABLED,
                               command=lambda a=action: self._playlist_list_action(a))
            button.pack(side=tk.LEFT, padx=(0, 6))
            self._playlist_list_buttons[action] = button
        playlist_clear_actions = tk.Frame(playlist_page)
        playlist_clear_actions.grid(row=6, column=0, columnspan=2, sticky="w", pady=(6, 0))
        for action in (*PLAYLIST_SLOT_CLEAR_ACTIONS, *PLAYLIST_SLOT_SWAP_ACTIONS):
            button = tk.Button(playlist_clear_actions, text=BUTTON_LABELS[action], state=tk.DISABLED,
                               command=lambda a=action: self._playlist_list_action(a))
            button.pack(side=tk.LEFT, padx=(0, 6))
            self._playlist_list_buttons[action] = button
        playlist_append_actions = tk.Frame(playlist_page)
        playlist_append_actions.grid(row=7, column=0, columnspan=2, sticky="w", pady=(6, 0))
        for action in PLAYLIST_SLOT_APPEND_ACTIONS:
            button = tk.Button(playlist_append_actions, text=BUTTON_LABELS[action], state=tk.DISABLED,
                               command=lambda a=action: self._playlist_list_action(a))
            button.pack(side=tk.LEFT, padx=(0, 6))
            self._playlist_list_buttons[action] = button
        self._make_playlist_search("playlists", playlist_page, 8, self._playlist_list, columnspan=2)

        browse_page = self._tab_pages["file_browse"]
        self._browse_location: str | None = None
        self._browse_entries: list[BrowseEntry] = []
        self._browse_location_label = tk.Label(browse_page, anchor="w", justify="left")
        self._browse_location_label.grid(row=0, column=0, sticky="new")
        browse_page.rowconfigure(0, weight=0)
        browse_page.rowconfigure(1, weight=1)
        list_frame = tk.Frame(browse_page)
        list_frame.grid(row=1, column=0, sticky="nsew", pady=(4, 0))
        list_frame.rowconfigure(0, weight=1)
        list_frame.columnconfigure(0, weight=1)
        self._browse_list = tk.Listbox(
            list_frame, exportselection=False, background=COLORS["background"], foreground=COLORS["text"],
            selectbackground=COLORS["button_active_background"], selectforeground=COLORS["text"],
        )
        self._browse_list.grid(row=0, column=0, sticky="nsew")
        vertical_scroll = tk.Scrollbar(list_frame, orient=tk.VERTICAL, command=self._browse_list.yview)
        vertical_scroll.grid(row=0, column=1, sticky="ns")
        horizontal_scroll = tk.Scrollbar(list_frame, orient=tk.HORIZONTAL, command=self._browse_list.xview)
        horizontal_scroll.grid(row=1, column=0, sticky="ew")
        self._browse_list.configure(yscrollcommand=vertical_scroll.set, xscrollcommand=horizontal_scroll.set)
        self._browse_list.bind("<<ListboxSelect>>", self._browse_selection_changed)
        self._browse_list.bind("<Button-1>", self._toggle_selected_list_item)
        self._browse_list.bind("<Double-Button-1>", self._browse_double_click)
        self._browse_error_label = tk.Label(browse_page, anchor="w", justify="left")
        self._browse_error_label.grid(row=2, column=0, sticky="ew")
        browse_buttons = tk.Frame(browse_page)
        browse_buttons.grid(row=3, column=0, sticky="w", pady=(6, 0))
        self._browse_buttons: dict[str, object] = {}
        for action in ("home", "select", "media", "playlist"):
            button = tk.Button(
                browse_buttons, text=BUTTON_LABELS["browse_" + action],
                command=lambda name=action: self._browse_action(name),
            )
            button.pack(side=tk.LEFT, padx=(0, 6))
            self._browse_buttons[action] = button
        browse_delete_buttons = tk.Frame(browse_page)
        browse_delete_buttons.grid(row=6, column=0, sticky="w", pady=(6, 0))
        for action, label in (
            ("delete_media", "browse_delete_media"),
            ("delete_playlist", "browse_delete_playlist"),
        ):
            button = tk.Button(
                browse_delete_buttons, text=BUTTON_LABELS[label],
                command=lambda name=action: self._browse_action(name),
            )
            button.pack(side=tk.LEFT, padx=(0, 6))
            self._browse_buttons[action] = button
        self._browse_delete_results: queue.Queue[str] = queue.Queue()
        browse_add_buttons = tk.Frame(browse_page)
        browse_add_buttons.grid(row=4, column=0, sticky="w", pady=(6, 0))
        self._browse_recursive = False
        for action in ("add_current", "add_a", "add_b", "recursive"):
            label = (
                BUTTON_LABELS["add_playlist"] if action == "add_current"
                else BUTTON_LABELS["add_to_playlist_a"] if action == "add_a"
                else BUTTON_LABELS["add_to_playlist_b"] if action == "add_b"
                else BUTTON_LABELS["browse_recursive"]
            )
            button = tk.Button(
                browse_add_buttons, text=label, command=lambda name=action: self._browse_action(name),
            )
            button.pack(side=tk.LEFT, padx=(0, 6))
            self._browse_buttons[action] = button
        browse_search = tk.Frame(browse_page)
        browse_search.grid(row=5, column=0, sticky="ew", pady=(6, 0))
        browse_search.columnconfigure(0, weight=1)
        self._browse_search_entry = tk.Entry(
            browse_search, background=COLORS["button_background"], foreground=COLORS["text"],
            insertbackground=COLORS["text"],
        )
        self._browse_search_entry.grid(row=0, column=0, sticky="ew", padx=(0, 6))
        self._browse_search_matches: list[dict[str, str | None]] = []
        self._browse_search_index = -1
        self._browse_search_wrap = False
        self._browse_search_recursive = False
        self._browse_search_operation = ""
        for column, action in enumerate(
            ("search", "search_recursive", "search_next", "search_prev", "search_wrap"), start=1,
        ):
            button = tk.Button(
                browse_search, text=BUTTON_LABELS["browse_" + action],
                command=lambda name=action: self._browse_search_action(name),
            )
            button.grid(row=0, column=column, padx=(0, 6))
            self._browse_buttons[action] = button
        self._browse_search_entry.bind("<Return>", lambda _: self._browse_search_action("search"))
        self._browse_show(None)

        auth_page = self._tab_pages["auth"]
        auth_page.rowconfigure(0, weight=0)
        auth_line = tk.Frame(auth_page)
        auth_line.grid(row=0, column=0, sticky="ew")
        auth_line.columnconfigure(1, weight=1)
        tk.Label(auth_line, text="password").grid(row=0, column=0, padx=(0, 6))
        self._auth_password = tk.Entry(auth_line, background=COLORS["button_background"],
                                       foreground=COLORS["text"], insertbackground=COLORS["text"])
        self._auth_password.grid(row=0, column=1, sticky="ew", padx=(0, 6))
        self._auth_password.bind("<FocusOut>", self._auth_save_password)
        self._auth_password.bind("<Return>", self._auth_save_password)
        self._auth_enforcing = tk.Button(auth_line, text="enforcing", command=self._auth_toggle)
        self._auth_enforcing.grid(row=0, column=2)
        self._auth_lists: dict[str, object] = {}
        self._auth_buttons: dict[str, object] = {}
        self._auth_list_values: dict[str, tuple[str, ...]] = {}
        for row, (name, title, action) in enumerate((
            ("local", "local MAC addresses", ""),
            ("allowed", "allowed MAC addresses", "remove"),
            ("active", "active MAC addresses", "add"),
        ), start=1):
            auth_page.rowconfigure(row, weight=1)
            group = tk.Frame(auth_page)
            group.grid(row=row, column=0, sticky="nsew", pady=(5, 0))
            group.rowconfigure(1, weight=1)
            group.columnconfigure(0, weight=1)
            tk.Label(group, text=title, anchor="w").grid(row=0, column=0, sticky="ew")
            box = tk.Listbox(group, height=2, exportselection=False, background=COLORS["background"],
                             foreground=COLORS["text"], selectbackground=COLORS["button_active_background"],
                             selectforeground=COLORS["text"])
            box.grid(row=1, column=0, sticky="nsew")
            self._auth_lists[name] = box
            if action:
                box.bind("<<ListboxSelect>>", lambda event: self._auth_selection_changed())
                button = tk.Button(group, text=action, state=tk.DISABLED,
                                   command=lambda n=name, a=action: self._auth_list_action(n, a))
                button.grid(row=2, column=0, sticky="w")
                self._auth_buttons[action] = button
        self._auth_unknown = tk.Label(auth_page, anchor="w", justify="left")
        self._auth_unknown.grid(row=4, column=0, sticky="ew")
        if self._auth is None:
            self._auth_password.configure(state=tk.DISABLED)
            self._auth_enforcing.configure(state=tk.DISABLED)

        record_page = self._tab_pages["record"]
        record_page.rowconfigure(0, weight=0)
        record_controls = tk.Frame(record_page)
        record_controls.grid(row=0, column=0, sticky="w")
        self._record_source_buttons: dict[str, tk.Button] = {}
        for action in RECORD_SOURCE_ACTIONS:
            button = tk.Button(record_controls, text=BUTTON_LABELS[action],
                               command=lambda a=action: self._control.perform(a))
            button.pack(side=tk.LEFT, padx=(0, 6))
            self._record_source_buttons[action] = button
        record_action_line = tk.Frame(record_page)
        record_action_line.grid(row=1, column=0, sticky="w", pady=(8, 0))
        self._record_buttons: dict[str, tk.Button] = {}
        for action in RECORD_ACTIONS:
            button = tk.Button(record_action_line, text=BUTTON_LABELS[action],
                               command=lambda a=action: self._control.perform(a))
            button.pack(side=tk.LEFT, padx=(0, 6))
            self._record_buttons[action] = button
        self._record_path_label = tk.Label(record_page, anchor="w", justify="left")
        self._record_path_label.grid(row=2, column=0, sticky="ew", pady=(6, 0))
        self._dismissed_record_path = ""
        record_completion_line = tk.Frame(record_page)
        record_completion_line.grid(row=3, column=0, sticky="w", pady=(6, 0))
        for action in RECORD_COMPLETION_ACTIONS:
            button = tk.Button(record_completion_line, text=BUTTON_LABELS[action],
                               command=self._done_recording, state=tk.DISABLED)
            self._record_buttons[action] = button
            button.pack(side=tk.LEFT)

        xplayer_page = self._tab_pages["xplayer"]
        xplayer_page.rowconfigure(0, weight=0)
        xplayer_page.rowconfigure(1, weight=0)
        xplayer_page.rowconfigure(2, weight=0)
        xplayer_page.rowconfigure(3, weight=0)
        xplayer_page.rowconfigure(4, weight=0)
        xplayer_page.rowconfigure(8, weight=1)
        self._xplayer_scan_button = tk.Button(
            xplayer_page, text=BUTTON_LABELS[XPLAYER_SCAN_ACTION],
            command=self._control.scan_xplayers,
        )
        self._xplayer_scan_button.grid(row=0, column=0, sticky="nw", pady=(0, 6))
        self._xplayer_buttons: dict[str, tk.Button] = {}
        self._xplayer_status_labels: dict[str, tk.Label] = {}
        for row, action in enumerate(XPLAYER_ACTIONS, start=1):
            line = tk.Frame(xplayer_page)
            line.grid(row=row, column=0, sticky="nw", pady=(0, 6))
            button = tk.Button(
                line, text=BUTTON_LABELS[action],
                command=lambda a=action: self._control.perform(a),
            )
            button.pack(side=tk.LEFT, padx=(0, 8))
            self._xplayer_buttons[action] = button
            self._xplayer_status_labels[action] = tk.Label(
                line, text="availability unknown", anchor="w",
            )
            self._xplayer_status_labels[action].pack(side=tk.LEFT)
        self._xplayer_preview_data = ""
        self._xplayer_control_buttons: dict[str, tk.Button] = {}
        xplayer_control_line = tk.Frame(xplayer_page)
        xplayer_control_line.grid(row=3, column=0, sticky="nw", pady=(0, 6))
        for action in XPLAYER_CONTROL_ACTIONS:
            button = tk.Button(
                xplayer_control_line, text=BUTTON_LABELS[action],
                command=lambda a=action: self._control.perform(a),
            )
            button.pack(side=tk.LEFT, padx=(0, 6))
            self._xplayer_control_buttons[action] = button
        xplayer_search_line = tk.Frame(xplayer_page)
        xplayer_search_line.grid(row=4, column=0, sticky="ew", pady=(0, 6))
        tk.Label(xplayer_search_line, text="search").pack(side=tk.LEFT, padx=(0, 6))
        self._xplayer_search_entry = tk.Entry(xplayer_search_line)
        self._xplayer_search_entry.pack(side=tk.LEFT, fill=tk.X, expand=True)
        self._xplayer_search_entry.bind("<Return>", self._xplayer_search)
        self._xplayer_search_clear_revision = 0
        xplayer_recorded_line = tk.Frame(xplayer_page)
        xplayer_recorded_line.grid(row=5, column=0, sticky="ew", pady=(0, 6))
        tk.Label(xplayer_recorded_line, text="recorded").pack(side=tk.LEFT, padx=(0, 6))
        self._xplayer_recorded_path = tk.StringVar()
        tk.Entry(
            xplayer_recorded_line, textvariable=self._xplayer_recorded_path,
            state="readonly", readonlybackground=COLORS["button_background"],
            foreground=COLORS["text"],
        ).pack(side=tk.LEFT, fill=tk.X, expand=True)
        xplayer_trim_line = tk.Frame(xplayer_page)
        xplayer_trim_line.grid(row=6, column=0, sticky="nw", pady=(0, 6))
        self._xplayer_trim_buttons = {}
        for action in XPLAYER_TRIM_ACTIONS:
            button = tk.Button(
                xplayer_trim_line, text=BUTTON_LABELS[action], state=tk.DISABLED,
                command=lambda a=action: self._control.perform(a),
            )
            button.pack(side=tk.LEFT, padx=(0, 6))
            self._xplayer_trim_buttons[action] = button
        xplayer_waveform_line = tk.Frame(xplayer_page)
        xplayer_waveform_line.grid(row=7, column=0, sticky="nw", pady=(0, 6))
        self._xplayer_waveform_canvases = []
        for _ in range(2):
            canvas = tk.Canvas(
                xplayer_waveform_line, width=128, height=64, background=COLORS["background"],
                highlightthickness=0, borderwidth=0,
            )
            canvas.pack(side=tk.LEFT, padx=(0, 6))
            self._xplayer_waveform_canvases.append(canvas)
        self._xplayer_waveform_render_key = None
        self._xplayer_preview_photo = None
        self._xplayer_preview_label = tk.Label(xplayer_page, anchor="nw")
        self._xplayer_preview_label.grid(row=8, column=0, sticky="nw")
        self._xplayer_window_state_label = tk.Label(xplayer_page, anchor="w")
        self._xplayer_window_state_label.grid(row=9, column=0, sticky="nw", pady=(6, 0))

        # The bottom line: the version, then the application-wide status in the space to its right.
        bottom_line = tk.Frame(frame)
        bottom_line.grid(row=3, column=0, sticky="ew", pady=(6, 0))
        self._version_label = tk.Label(bottom_line, text=f"version {__version__}", anchor="nw")
        self._version_label.pack(side=tk.LEFT, anchor="n")
        self._app_status_label = tk.Label(bottom_line, anchor="w", justify="left")
        self._app_status_label.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(16, 0))

        for label in (self._name_label, self._path_label, self._player_playlist_label,
                      self._status_label, self._app_status_label, self._record_path_label):
            label.bind("<Configure>", lambda event, widget=label: widget.configure(wraplength=event.width))
        self._selected_tab = ""
        self._select_tab(TABS[0])

        control.add_listener(self._on_status)
        if self._auth is not None:
            self._auth.add_listener(self._on_auth)
        self._system_volume = DesktopVolume(self._on_volume)
        self._system_volume.start()

    @staticmethod
    def _load_app_image() -> object | None:
        """The application image as a Pillow image, or None when it can not be shown."""
        path = find_app_image()
        if path is None:
            log.warning("The picture is gone / an empty frame waits for it / (%s not found)", APP_IMAGE_NAME)
            return None
        try:
            from PIL import Image
        except ImportError:
            log.warning("Pillow is not here / the picture stays in its file / pip install Pillow")
            return None
        try:
            with Image.open(path) as image:
                return image.convert("RGB")
        except OSError as error:
            log.warning("The picture will not load / its bytes are tangled and torn / (%s)", error)
            return None

    def _on_image_area_configure(self, area: object, event: object) -> None:
        self._image_area_sizes_pixels[area] = (event.width, event.height)
        if self._image_resize_job is not None:
            self._root.after_cancel(self._image_resize_job)
        self._image_resize_job = self._root.after(IMAGE_RESIZE_DELAY_MILLISECONDS, self._show_images)

    @staticmethod
    def _timeline_time(seconds: float | None) -> str:
        if seconds is None or not math.isfinite(seconds):
            return "--:--:--"
        total_seconds = max(0, int(seconds))
        days, remainder_seconds = divmod(total_seconds, 86400)
        hours, remainder_seconds = divmod(remainder_seconds, 3600)
        minutes, seconds_part = divmod(remainder_seconds, 60)
        if days:
            return f"{days:02d}:{hours:02d}:{minutes:02d}:{seconds_part:02d}"
        if hours:
            return f"{hours:02d}:{minutes:02d}:{seconds_part:02d}"
        if minutes:
            return f"{minutes:02d}:{seconds_part:02d}"
        return f"{seconds_part:02d}"

    def _draw_timeline(self) -> None:
        status = self._timeline_status
        position_seconds = status.current_position_seconds()
        drag = self._timeline_drag_state
        if drag and drag[0] == "media":
            position_seconds = drag[2]
        self._draw_timeline_row(self._timeline_canvas, self._timeline_elapsed, self._timeline_elapsed_width,
                                self._timeline_duration, position_seconds, status.duration_seconds, COLORS["timeline"])
        if status.playlist_timeline_visible:
            self._playlist_timeline_frame.grid()
            playlist_position_seconds = (status.playlist_position_base_seconds + position_seconds
                                         if status.playlist_position_base_seconds is not None else None)
            if drag and drag[0] == "playlist":
                playlist_position_seconds = drag[2]
            self._draw_timeline_row(
                self._playlist_timeline_canvas, self._playlist_timeline_elapsed,
                self._playlist_timeline_elapsed_width, self._playlist_timeline_duration,
                playlist_position_seconds, status.playlist_duration_seconds, COLORS["playlist_timeline"],
            )
            left_width = max(label.winfo_reqwidth() for label in (
                self._timeline_elapsed_width, self._timeline_elapsed,
                self._playlist_timeline_elapsed_width, self._playlist_timeline_elapsed,
            )) + 6
            right_width = max(self._timeline_duration.winfo_reqwidth(),
                              self._playlist_timeline_duration.winfo_reqwidth()) + 6
            for frame in (self._timeline_frame, self._playlist_timeline_frame):
                frame.columnconfigure(0, minsize=left_width)
                frame.columnconfigure(2, minsize=right_width)
        else:
            self._playlist_timeline_frame.grid_remove()
            self._timeline_frame.columnconfigure(0, minsize=0)
            self._timeline_frame.columnconfigure(2, minsize=0)

    def _timeline_drag_start(self, kind: str, event: tk.Event) -> None:
        status = self._timeline_status
        duration = status.duration_seconds if kind == "media" else status.playlist_duration_seconds
        if (not status.media_path or duration is None or not math.isfinite(duration) or duration <= 0
                or (kind == "playlist" and not status.playlist_timeline_visible)):
            return
        self._timeline_drag_state = (kind, duration, 0.0, status.media_id, status.playback_request_id)
        self._timeline_drag_move(event)

    def _timeline_drag_move(self, event: tk.Event) -> None:
        drag = self._timeline_drag_state
        if drag is None:
            return
        canvas = self._timeline_canvas if drag[0] == "media" else self._playlist_timeline_canvas
        left, right = 8, max(8, canvas.winfo_width() - 8)
        if right <= left:
            return
        fraction = max(0.0, min(1.0, (event.x - left) / (right - left)))
        self._timeline_drag_state = (drag[0], drag[1], drag[1] * fraction, drag[3], drag[4])
        self._draw_timeline()

    def _timeline_drag_end(self, event: tk.Event) -> None:
        if self._timeline_drag_state is None:
            return
        self._timeline_drag_move(event)
        kind, _, position, media_id, request_id = self._timeline_drag_state
        self._timeline_drag_state = None
        if kind == "media":
            self._control.seek_media(position, media_id)
        else:
            self._control.seek_playlist(position, media_id, request_id)
        self._draw_timeline()

    def _draw_timeline_row(self, canvas: tk.Canvas, elapsed: tk.Label, elapsed_width: tk.Label, duration: tk.Label,
                           position_seconds: float | None, duration_seconds: float | None, color: str) -> None:
        duration_known = duration_seconds is not None and math.isfinite(duration_seconds) and duration_seconds >= 0
        elapsed.configure(text=self._timeline_time(position_seconds))
        duration_text = self._timeline_time(duration_seconds if duration_known else None)
        duration.configure(text=duration_text)
        elapsed_width.configure(text=duration_text)
        canvas.delete("all")
        left_pixels, right_pixels, y_pixels = 8, max(8, canvas.winfo_width() - 8), 13
        canvas.create_line(left_pixels, y_pixels, right_pixels, y_pixels, fill=color, width=2)
        canvas.create_line(left_pixels + 10, y_pixels - 4, left_pixels, y_pixels,
                           left_pixels + 10, y_pixels + 4, fill=color, width=2)
        canvas.create_line(right_pixels - 10, y_pixels - 4, right_pixels, y_pixels,
                           right_pixels - 10, y_pixels + 4, fill=color, width=2)
        if duration_known and duration_seconds is not None and position_seconds is not None:
            fraction = min(1.0, max(0.0, position_seconds / duration_seconds)) if duration_seconds > 0 else 0
            x_pixels = left_pixels + (right_pixels - left_pixels) * fraction
            tip_pixels = y_pixels + 4
            canvas.create_line(x_pixels, 33.5, x_pixels, tip_pixels, fill=color, width=2)
            canvas.create_line(x_pixels - 3, tip_pixels + 7.5, x_pixels, tip_pixels,
                               x_pixels + 3, tip_pixels + 7.5, fill=color, width=2)

    def _draw_volume(self) -> None:
        canvas = self._volume_canvas
        canvas.delete("all")
        top_pixels, bottom_pixels, x_pixels = 12, max(12, canvas.winfo_height() - 12), 14
        color = COLORS["button_border"]
        canvas.create_line(x_pixels, top_pixels, x_pixels, bottom_pixels, fill=color, width=2)
        canvas.create_line(x_pixels - 4, top_pixels + 10, x_pixels, top_pixels,
                           x_pixels + 4, top_pixels + 10, fill=color, width=2)
        canvas.create_line(x_pixels - 4, bottom_pixels - 10, x_pixels, bottom_pixels,
                           x_pixels + 4, bottom_pixels - 10, fill=color, width=2)
        if self._volume_percent is None:
            return
        y_pixels = bottom_pixels - (bottom_pixels - top_pixels) * self._volume_percent / 100
        tip_pixels = x_pixels + 4
        canvas.create_line(34.5, y_pixels, tip_pixels, y_pixels, fill=color, width=2)
        canvas.create_line(tip_pixels + 7.5, y_pixels - 3, tip_pixels, y_pixels,
                           tip_pixels + 7.5, y_pixels + 3, fill=color, width=2)

    def _volume_drag(self, event: tk.Event) -> None:
        if self._volume_percent is None:
            return
        self._volume_canvas.focus_set()
        top_pixels, bottom_pixels = 12, max(13, self._volume_canvas.winfo_height() - 12)
        self._set_volume(round(100 * (bottom_pixels - event.y) / (bottom_pixels - top_pixels)))

    def _change_volume(self, delta_percent: int) -> None:
        if self._volume_percent is not None:
            self._set_volume(self._volume_percent + delta_percent)

    def _set_volume(self, percent: int) -> None:
        self._volume_percent = max(0, min(100, percent))
        self._volume_generation = self._system_volume.set(self._volume_percent)
        self._draw_volume()

    def _on_volume(self, percent: int | None, message: str, generation: int) -> None:
        with self._volume_lock:
            self._volume_update = (percent, message, generation)
        self._wake()

    def _tick_timeline(self) -> None:
        self._timeline_job = None
        self._draw_timeline()
        if self._timeline_status.state == STATE_PLAYING:
            self._timeline_job = self._root.after(TIMELINE_UPDATE_MILLISECONDS, self._tick_timeline)

    def _show_images(self) -> None:
        """Fit the image inside each area, keeping its proportions and never enlarging it."""
        import base64
        import io

        from PIL import Image

        self._image_resize_job = None
        image_width_pixels, image_height_pixels = self._image_source.size
        photos: dict[tuple[int, int], object] = {}
        for area, (area_width_pixels, area_height_pixels) in self._image_area_sizes_pixels.items():
            scale = min(1.0, area_width_pixels / image_width_pixels, area_height_pixels / image_height_pixels)
            size_pixels = (max(1, int(image_width_pixels * scale)), max(1, int(image_height_pixels * scale)))
            photo = photos.get(size_pixels) or self._image_photos.get(size_pixels)
            if photo is None:
                resized = self._image_source.resize(size_pixels, Image.LANCZOS)
                output = io.BytesIO()
                resized.save(output, format="PNG")
                photo = self._tk.PhotoImage(
                    data=base64.b64encode(output.getvalue()).decode("ascii"),
                    master=self._root,
                )
            photos[size_pixels] = photo
            self._image_labels[area].configure(image=photo)
        self._image_photos = photos  # pages share a size, so usually this is one image

    def _select_tab(self, tab: str) -> None:
        """Show one tab's page; the choice belongs to this interface alone."""
        if tab == "xplayer" and self._selected_tab != "xplayer":
            self._control.detect_xplayers()
        if self._selected_tab == "xplayer" and tab != "xplayer":
            self._control.clear_xplayer_recording()
        if (tab == "record" and self._selected_tab != "record"
                and self._control.status().record_successful):
            self._dismissed_record_path = self._control.status().record_path
            self._record_path_label.configure(text="")
        if self._selected_tab != tab and self._playlist_editor is not None:
            self._finish_playlist_edit(True)
        if tab in ("playlist", "playlists") and self._selected_tab != tab:
            self._control.refresh_playlists()
        self._selected_tab = tab
        self._tab_pages[tab].tkraise()
        for name, button in self._tab_buttons.items():
            selected = name == tab
            button.configure(
                relief=self._tk.SUNKEN if selected else self._tk.RAISED,
                background=COLORS["button_active_background" if selected else "button_background"],
            )
        self._update_spinner()

    def _done_recording(self) -> None:
        self._dismissed_record_path = self._control.status().record_path
        self._record_path_label.configure(text="")
        self._control.perform("done_recording")
        self._select_tab("player")

    def _set_search_busy(self, tab: str, busy: bool) -> None:
        if busy:
            self._busy_search_tabs.add(tab)
        else:
            self._busy_search_tabs.discard(tab)
        self._update_spinner()

    def _spinner_active(self) -> bool:
        return (
            self._xplayer_input_active
            or self._selected_tab == "player" and self._playlist_duration_calculating
            or self._selected_tab in self._busy_search_tabs
        )

    def _update_spinner(self) -> None:
        if self._spinner_active():
            if not self._spinner_canvas.winfo_ismapped():
                self._spinner_canvas.pack(side=self._tk.LEFT, padx=(8, 0))
            if self._xplayer_input_active and not self._pointer_canvas.winfo_ismapped():
                self._pointer_canvas.pack(side=self._tk.LEFT, padx=(0, 0))
            self._draw_spinner()
            if self._spinner_job is None:
                self._spinner_job = self._root.after(50, self._tick_spinner)
        else:
            if self._spinner_job is not None:
                self._root.after_cancel(self._spinner_job)
                self._spinner_job = None
            self._spinner_canvas.pack_forget()
        if not self._xplayer_input_active:
            self._pointer_canvas.pack_forget()

    def _draw_spinner(self) -> None:
        canvas = self._spinner_canvas
        canvas.delete("all")
        center_x = center_y = 19
        for offset in (0, 120, 240):
            angle = math.radians(self._spinner_angle + offset)
            tip_x = center_x + math.cos(angle) * 14
            tip_y = center_y + math.sin(angle) * 14
            base_x = tip_x - math.cos(angle) * 6
            base_y = tip_y - math.sin(angle) * 6
            perpendicular_x = -math.sin(angle) * 3.5
            perpendicular_y = math.cos(angle) * 3.5
            color = COLORS["timeline"]
            canvas.create_line(center_x, center_y, tip_x, tip_y, fill=color, width=2)
            canvas.create_line(
                base_x + perpendicular_x, base_y + perpendicular_y, tip_x, tip_y,
                fill=color, width=2,
            )
            canvas.create_line(
                base_x - perpendicular_x, base_y - perpendicular_y, tip_x, tip_y,
                fill=color, width=2,
            )
        self._draw_pointer()

    def _draw_pointer(self) -> None:
        canvas = self._pointer_canvas
        canvas.delete("all")
        if not self._xplayer_input_active:
            return
        angle = math.radians(self._spinner_angle)
        points = ((-9, -13), (-9, 11), (-3, 6), (2, 14), (6, 12), (1, 4), (10, 4))
        transformed = []
        center_x = center_y = 19
        for x, y in points:
            transformed.extend((
                center_x + x * math.cos(angle) - y * math.sin(angle),
                center_y + x * math.sin(angle) + y * math.cos(angle),
            ))
        canvas.create_polygon(
            *transformed, outline=COLORS["timeline"], fill=COLORS["background"], width=2,
        )

    def _tick_spinner(self) -> None:
        self._spinner_job = None
        if not self._spinner_active():
            return
        self._spinner_angle = (self._spinner_angle - 2.25) % 360
        self._draw_spinner()
        self._spinner_job = self._root.after(50, self._tick_spinner)

    def _toggle_selected_list_item(self, event: object) -> str | None:
        listbox = event.widget
        index = listbox.nearest(event.y)
        bounds = listbox.bbox(index)
        if index in listbox.curselection() and bounds and bounds[1] <= event.y < bounds[1] + bounds[3]:
            listbox.selection_clear(index)
            listbox.event_generate("<<ListboxSelect>>")
            return "break"
        return None

    def _playlist_selected(self, _event: object) -> None:
        self._update_playlist_list_buttons()

    def _update_playlist_list_buttons(self) -> None:
        selected = self._playlist_list.curselection()
        has_selection = bool(selected and self._playlist_entries and selected[0] < len(self._playlist_entries))
        status = self._control.status()
        for action in PLAYLIST_SLOT_SET_ACTIONS:
            self._playlist_list_buttons[action].configure(
                state=self._tk.NORMAL if has_selection else self._tk.DISABLED,
            )
        for action in ("play_playlist", "remove_playlist"):
            self._playlist_list_buttons[action].configure(
                state=self._tk.NORMAL if has_selection or bool(status.playlist_path) else self._tk.DISABLED,
            )
        for action, populated in (
            ("append_a_to_showing", status.playlist_a is not None),
            ("clear_current_playlist_slot", bool(status.playlist_path)),
            ("clear_a_playlist_slot", status.playlist_a is not None),
            ("clear_b_playlist_slot", status.playlist_b is not None),
            ("swap_current_and_a", bool(status.playlist_path) or status.playlist_a is not None),
            ("swap_current_and_b", bool(status.playlist_path) or status.playlist_b is not None),
            ("swap_a_and_b", status.playlist_a is not None or status.playlist_b is not None),
        ):
            self._playlist_list_buttons[action].configure(
                state=self._tk.NORMAL if populated else self._tk.DISABLED,
            )

    def _playlist_list_action(self, action: str) -> None:
        if action in PLAYLIST_SLOT_SET_ACTIONS:
            selected = self._playlist_list.curselection()
            if not selected or not self._playlist_entries or selected[0] >= len(self._playlist_entries):
                return
            path = self._playlist_entries[selected[0]][1]
            slot = action.removeprefix("set_slot_")
            self._control.set_playlist_slot(slot, path)
            return
        if action in (*PLAYLIST_SLOT_APPEND_ACTIONS, *PLAYLIST_SLOT_CLEAR_ACTIONS, *PLAYLIST_SLOT_SWAP_ACTIONS):
            self._control.perform(action)
            return
        selected = self._playlist_list.curselection()
        path = (self._playlist_entries[selected[0]][1]
                if selected and self._playlist_entries and selected[0] < len(self._playlist_entries)
                else self._control.status().playlist_path)
        if not path:
            return
        if action == "play_playlist":
            self._control.play_playlist(path)
            self._select_tab("player")
        elif action == "remove_playlist":
            self._control.remove_playlist(path)

    def _playlist_file_selected(self, _event: object = None) -> None:
        selected = bool(self._playlist_file_list.curselection())
        self._playlist_detail_buttons["remove_entry"].configure(
            state=self._tk.NORMAL if selected else self._tk.DISABLED,
        )

    def _playlist_file_double_click(self, event: object) -> str | None:
        index = self._playlist_file_list.nearest(event.y)
        bounds = self._playlist_file_list.bbox(index)
        if bounds is None or not bounds[1] <= event.y < bounds[1] + bounds[3]:
            return
        self._playlist_file_list.selection_clear(0, self._tk.END)
        self._playlist_file_list.selection_set(index)
        self._playlist_file_selected()
        self._playlist_file_action("play_entry")
        return "break"

    def _playlist_file_action(self, action: str) -> None:
        if not self._playlist_files_key or not self._playlist_files_key[0]:
            return
        path, _, revision = self._playlist_files_key
        if action in ("play_entry", "remove_entry"):
            selected = self._playlist_file_list.curselection()
            if not selected and (action == "remove_entry" or not self._playlist_files_key[1]):
                return
            if action == "play_entry":
                self._control.play_playlist_entry(path, revision, selected[0] if selected else 0)
                self._select_tab("player")
            else:
                self._control.remove_playlist_entry(path, revision, selected[0])
        elif action in ("randomize_order", "randomize_new"):
            self._control.randomize_playlist(path, revision, action == "randomize_new")

    def _xplayer_search(self, _event: object) -> str:
        self._control.search_xplayer(self._xplayer_search_entry.get())
        return "break"

    @staticmethod
    def _playlist_slot(status: PlayerStatus, slot: str) -> tuple[str, str] | None:
        selected = ((status.playlist_path, status.playlist_name) if slot == "current"
                    else status.playlist_a if slot == "a" else status.playlist_b)
        return selected if selected and selected[0] else None

    def _edit_playlist_name(self, slot: str, label: tk.Label) -> None:
        if self._playlist_editor is not None:
            self._finish_playlist_edit(True)
        status = self._control.status()
        self._render(status)
        selected = self._playlist_slot(status, slot)
        if not selected or not selected[0]:
            return
        editor = self._tk.Entry(label, background=COLORS["button_background"], foreground=COLORS["text"],
                                insertbackground=COLORS["text"])
        editor.insert(0, selected[1])
        editor.place(x=0, y=0, relwidth=1, relheight=1)
        self._playlist_editor = editor
        self._playlist_edit_slot = slot
        self._playlist_edit_value = selected
        editor.bind("<Return>", lambda event: self._finish_playlist_edit(True, editor))
        editor.bind("<Escape>", lambda event: self._finish_playlist_edit(False, editor))
        editor.bind("<FocusOut>", lambda event: self._finish_playlist_edit(True, editor))
        editor.focus_set()
        editor.selection_range(0, self._tk.END)

    def _finish_playlist_edit(self, save: bool, expected: tk.Entry | None = None) -> None:
        editor = self._playlist_editor
        selected = self._playlist_edit_value
        if editor is None or selected is None or (expected is not None and expected is not editor):
            return
        name = editor.get()
        slot = self._playlist_edit_slot
        self._playlist_editor = None
        self._playlist_edit_slot = ""
        self._playlist_edit_value = None
        editor.destroy()
        if save and name != selected[1]:
            if self._playlist_slot(self._control.status(), slot) != selected:
                self._control.report("Playlist changed; rename canceled")
            elif not name.strip():
                self._control.report("Playlist name cannot be empty")
            else:
                self._control.rename_playlist(Path(selected[0]), name)

    def _make_playlist_search(
        self, name: str, page: tk.Frame, row: int, listbox: tk.Listbox, columnspan: int = 1,
    ) -> None:
        frame = self._tk.Frame(page)
        frame.grid(row=row, column=0, columnspan=columnspan, sticky="ew", pady=(6, 0))
        frame.columnconfigure(0, weight=1)
        entry = self._tk.Entry(
            frame, background=COLORS["button_background"], foreground=COLORS["text"],
            insertbackground=COLORS["text"],
        )
        entry.grid(row=0, column=0, sticky="ew", padx=(0, 6))
        buttons: dict[str, tk.Button] = {}
        for column, action in enumerate(("search", "search_next", "search_prev", "search_wrap"), start=1):
            button = self._tk.Button(
                frame, text=BUTTON_LABELS["browse_" + action],
                command=lambda n=name, a=action: self._playlist_search_action(n, a),
            )
            button.grid(row=0, column=column, padx=(0, 6))
            buttons[action] = button
        status = self._tk.Label(frame, anchor="w", justify="left")
        status.grid(row=1, column=0, columnspan=5, sticky="ew", pady=(3, 0))
        self._playlist_searches[name] = {
            "entry": entry, "buttons": buttons, "status": status, "listbox": listbox,
            "matches": [], "index": -1, "wrap": False, "operation": "",
        }
        entry.bind("<Return>", lambda _: self._playlist_search_action(name, "search"))
        self._update_playlist_search_buttons(name)

    def _update_playlist_search_buttons(self, name: str) -> None:
        search = self._playlist_searches[name]
        buttons = search["buttons"]
        active = bool(search["matches"])
        for action in ("search_next", "search_prev"):
            buttons[action].configure(state=self._tk.NORMAL if active else self._tk.DISABLED)
        wrap = bool(search["wrap"])
        buttons["search_wrap"].configure(
            relief=self._tk.SUNKEN if wrap else self._tk.RAISED,
            background=COLORS["button_active_background" if wrap else "button_background"],
        )

    def _reset_playlist_search(self, name: str) -> None:
        search = self._playlist_searches[name]
        search["matches"] = []
        search["index"] = -1
        search["operation"] = ""
        search["status"].configure(text="")
        self._update_playlist_search_buttons(name)

    def _playlist_search_action(self, name: str, action: str) -> None:
        search = self._playlist_searches[name]
        if action == "search_wrap":
            search["wrap"] = not search["wrap"]
            self._update_playlist_search_buttons(name)
            if search["operation"]:
                self._playlist_search_status(name, str(search["operation"]))
            return
        if action == "search":
            self._set_search_busy("playlist" if name == "files" else "playlists", True)
            try:
                terms = search["entry"].get().casefold()
                matches = [index for index in range(search["listbox"].size())
                           if terms and terms in search["listbox"].get(index).casefold()]
                search["matches"] = matches
                search["index"] = -1
                search["operation"] = "search"
                self._playlist_search_status(name, "search")
                self._playlist_search_move(name, 1)
            finally:
                self._set_search_busy("playlist" if name == "files" else "playlists", False)
            return
        direction = 1 if action == "search_next" else -1
        tab = "playlist" if name == "files" else "playlists"
        self._set_search_busy(tab, True)
        try:
            search["operation"] = action
            self._playlist_search_status(name, action)
            self._playlist_search_move(name, direction)
        finally:
            self._set_search_busy(tab, False)

    def _playlist_search_status(self, name: str, operation: str) -> None:
        search = self._playlist_searches[name]
        search["operation"] = operation
        message = operation.replace("_", " ")
        if search["wrap"]:
            message += " wrap"
        search["status"].configure(text=message)

    def _playlist_search_move(self, name: str, direction: int) -> None:
        search = self._playlist_searches[name]
        matches = search["matches"]
        listbox = search["listbox"]
        if not matches:
            listbox.selection_clear(0, self._tk.END)
            search["status"].configure(text="no items found")
            self._update_playlist_search_buttons(name)
            return
        target = int(search["index"]) + direction
        if search["wrap"]:
            target %= len(matches)
        if not 0 <= target < len(matches):
            listbox.selection_clear(0, self._tk.END)
            search["status"].configure(text="no items found")
            return
        index = int(matches[target])
        search["index"] = target
        listbox.selection_clear(0, self._tk.END)
        listbox.selection_set(index)
        listbox.see(index)
        search["status"].configure(text="item found")
        self._update_playlist_search_buttons(name)
        if name == "files":
            self._playlist_file_selected()
        else:
            self._playlist_selected(None)

    def _browse_show(self, location: str | None, preserve_search: bool = False) -> None:
        try:
            entries = self._browser.list(location)
        except (OSError, ValueError) as error:
            self._browse_error_label.configure(text=f"Cannot browse: {error}")
            return
        self._browse_location = location
        self._browse_entries = entries
        self._browse_location_label.configure(text=location if location is not None else "home")
        self._browse_error_label.configure(text="")
        if not preserve_search:
            self._browse_search_generation += 1
            self._busy_search_tabs.discard("file_browse")
            self._browse_search_matches = []
            self._browse_search_index = -1
            self._browse_search_operation = ""
            self._browse_search_roots = set()
        self._browse_list.delete(0, self._tk.END)
        for entry in entries:
            self._browse_list.insert(self._tk.END, entry.name)
        self._browse_selection_changed()
        self._update_browse_search_buttons()

    def _browse_selection_changed(self, _event: object = None) -> None:
        selected = self._browse_list.curselection()
        entry = self._browse_entries[selected[0]] if selected else None
        kind = entry.kind if entry else ""
        add_enabled = (
            self._browse_location is not None and (entry is None or kind in ("directory", "media"))
            or self._browse_location is None and kind == "directory"
        ) and not (entry and entry.name == "..")
        for action, enabled in (
            ("home", self._browse_location is not None),
            ("select", kind == "directory"),
            ("media", kind == "media"),
            ("playlist", kind == "playlist"),
            ("add_current", add_enabled),
            ("add_a", add_enabled),
            ("add_b", add_enabled),
            ("recursive", self._browse_location is not None or kind == "directory"),
            ("delete_media", kind == "media"),
            ("delete_playlist", kind == "playlist"),
        ):
            self._browse_buttons[action].configure(state=self._tk.NORMAL if enabled else self._tk.DISABLED)
        self._browse_buttons["recursive"].configure(
            relief=self._tk.SUNKEN if self._browse_recursive else self._tk.RAISED,
            background=COLORS[
                "button_active_background" if self._browse_recursive else "button_background"
            ],
        )

    def _browse_action(self, action: str) -> None:
        selected = self._browse_list.curselection()
        if action == "home":
            self._browse_show(None)
            return
        if action in ("delete_media", "delete_playlist"):
            if not selected:
                return
            entry = self._browse_entries[selected[0]]
            kind = "media" if action == "delete_media" else "playlist"
            if entry.kind != kind:
                return
            try:
                path = self._browser.require_file(entry.path, kind)
            except (OSError, ValueError) as error:
                self._browse_error_label.configure(text=f"Cannot delete: {error}")
                return
            self._control.delete_browse_file(path, kind, self._browse_delete_complete)
            return
        if action == "recursive":
            self._browse_recursive = not self._browse_recursive
            self._browse_selection_changed()
            return
        if action in ("add_current", "add_a", "add_b"):
            try:
                files = self._browser.playlist_files(
                    self._browse_location, self._browse_entries[selected[0]].path if selected else None,
                    self._browse_recursive,
                )
            except (OSError, ValueError) as error:
                self._browse_error_label.configure(text=f"Cannot add to playlist: {error}")
                return
            self._browse_error_label.configure(text="")
            target = "current" if action == "add_current" else "a" if action == "add_a" else "b"
            self._control.add_browse_to_playlist(target, files)
            return
        if not selected:
            return
        entry = self._browse_entries[selected[0]]
        if action == "select" and entry.kind == "directory":
            self._browse_show(entry.path)
        elif action in ("media", "playlist") and entry.kind == action:
            try:
                path = self._browser.require_file(entry.path, action)
            except (OSError, ValueError) as error:
                self._browse_error_label.configure(text=f"Cannot open: {error}")
                return
            if action == "media":
                self._control.open_and_play(path)
                self._select_tab("player")
            else:
                self._control.open_playlist(path)
                self._select_tab("playlist")

    def _browse_delete_complete(self, error: str) -> None:
        self._browse_delete_results.put(error)
        self._wake()

    def _update_browse_search_buttons(self) -> None:
        active = bool(self._browse_search_matches)
        self._browse_buttons["search_next"].configure(state=self._tk.NORMAL if active else self._tk.DISABLED)
        self._browse_buttons["search_prev"].configure(state=self._tk.NORMAL if active else self._tk.DISABLED)
        self._browse_buttons["search_wrap"].configure(
            relief=self._tk.SUNKEN if self._browse_search_wrap else self._tk.RAISED,
            background=COLORS[
                "button_active_background" if self._browse_search_wrap else "button_background"
            ],
        )

    def _update_browse_search_status(self, operation: str) -> None:
        self._browse_search_operation = operation
        if operation == "search_recursive":
            message = "search recursive"
        elif operation in ("search", "search_next", "search_prev"):
            prefix = "search recursive " if self._browse_search_recursive else ""
            message = prefix + operation.replace("_", " ")
        else:
            return
        if self._browse_search_wrap:
            message += " wrap"
        self._browse_error_label.configure(text=message)

    def _browse_search_action(self, action: str) -> None:
        if action == "search_wrap":
            self._browse_search_wrap = not self._browse_search_wrap
            self._update_browse_search_buttons()
            if self._browse_search_operation:
                self._update_browse_search_status(self._browse_search_operation)
            return
        if action in ("search", "search_recursive"):
            self._browse_search_recursive = action == "search_recursive"
            self._update_browse_search_status(action)
            self._browse_search_generation += 1
            generation = self._browse_search_generation
            location = self._browse_location
            terms = self._browse_search_entry.get()
            recursive = action == "search_recursive"
            selected_rows = self._browse_list.curselection()
            selected = (self._browse_entries[selected_rows[0]].path
                        if recursive and location is None and selected_rows else None)
            self._browse_search_roots = set()
            self._set_search_busy("file_browse", True)

            def search() -> None:
                try:
                    roots = self._browser.search_roots(location, selected) if recursive else []
                    matches = self._browser.search(location, terms, recursive, selected)
                except (OSError, ValueError) as error:
                    self._browse_search_results.put((generation, None, str(error), []))
                else:
                    self._browse_search_results.put((generation, matches, "", roots))
                self._wake()

            threading.Thread(target=search, name="BrowseSearch", daemon=True).start()
            return
        direction = 1 if action == "search_next" else -1
        self._set_search_busy("file_browse", True)
        try:
            self._update_browse_search_status("search_next" if direction > 0 else "search_prev")
            self._browse_search_move(direction)
        finally:
            self._set_search_busy("file_browse", False)

    def _browse_search_move(self, direction: int) -> None:
        matches = self._browse_search_matches
        if not matches:
            self._browse_list.selection_clear(0, self._tk.END)
            self._browse_error_label.configure(text="no items found")
            self._update_browse_search_buttons()
            return
        target = self._browse_search_index + direction
        if self._browse_search_wrap and matches:
            target %= len(matches)
        if not 0 <= target < len(matches):
            self._browse_list.selection_clear(0, self._tk.END)
            self._browse_error_label.configure(text="no items found")
            return
        result = matches[target]
        if self._browse_search_recursive and result.get("root") not in self._browse_search_roots:
            self._browse_list.selection_clear(0, self._tk.END)
            self._browse_error_label.configure(text="no items found")
            return
        location = result["location"]
        if location != self._browse_location:
            self._browse_show(location, preserve_search=True)
        else:
            self._browse_list.selection_clear(0, self._tk.END)
        index = next((i for i, entry in enumerate(self._browse_entries)
                      if entry.path == result["path"]), None)
        if index is None:
            self._browse_list.selection_clear(0, self._tk.END)
            self._browse_error_label.configure(text="no items found")
            return
        self._browse_search_index = target
        self._browse_list.selection_set(index)
        self._browse_list.see(index)
        self._browse_error_label.configure(text="item found")
        self._browse_selection_changed()
        self._update_browse_search_buttons()

    def _browse_double_click(self, event: object) -> str | None:
        index = self._browse_list.nearest(event.y)
        bounds = self._browse_list.bbox(index)
        if bounds is None or not bounds[1] <= event.y < bounds[1] + bounds[3]:
            return None
        self._browse_list.selection_clear(0, self._tk.END)
        self._browse_list.selection_set(index)
        self._browse_selection_changed()
        kind = self._browse_entries[index].kind
        if kind in ("directory", "media", "playlist"):
            self._browse_action("select" if kind == "directory" else kind)
        return "break"

    def request_quit(self) -> None:
        """Thread-safe request to close the window."""
        self._quit_requested.set()
        self._wake()

    def _on_auth(self) -> None:
        self._wake()

    def _update_auth(
        self, *, password: str | None = None, enforcing: bool | None = None,
        add: str | None = None, remove: str | None = None,
    ) -> None:
        auth = self._auth
        if auth is None or self._auth_executor is None:
            return

        def update() -> None:
            try:
                auth.update(password=password, enforcing=enforcing, add=add, remove=remove)
            except (OSError, ValueError) as error:
                log.error("Cannot save authentication settings: %s", error)
                self._control.report(f"Cannot save authentication settings: {error}")
                self._wake()

        self._auth_executor.submit(update)

    def _auth_save_password(self, _event: object) -> None:
        if self._auth is not None:
            value = self._auth_password.get()
            if value != self._auth.snapshot()["password"]:
                self._update_auth(password=value)

    def _auth_toggle(self) -> None:
        if self._auth is not None:
            self._update_auth(enforcing=not self._auth.snapshot()["enforcing"])

    def _auth_selection_changed(self) -> None:
        for name, action in (("allowed", "remove"), ("active", "add")):
            state = self._tk.NORMAL if self._auth_lists[name].curselection() else self._tk.DISABLED
            self._auth_buttons[action].configure(state=state)

    def _auth_list_action(self, name: str, action: str) -> None:
        box = self._auth_lists[name]
        selected = box.curselection()
        if selected:
            value = box.get(selected[0])
            if action == "add":
                self._update_auth(add=value)
            else:
                self._update_auth(remove=value)

    def _render_auth(self) -> None:
        if self._auth is None:
            return
        view = self._auth.snapshot()
        if self._root.focus_get() != self._auth_password and self._auth_password.get() != view["password"]:
            self._auth_password.delete(0, self._tk.END)
            self._auth_password.insert(0, view["password"])
        self._auth_enforcing.configure(
            background=COLORS["button_active_background"] if view["enforcing"] else COLORS["button_background"],
        )
        for name, key in (("local", "local_macs"), ("allowed", "allowed_macs"), ("active", "active_macs")):
            box = self._auth_lists[name]
            values = tuple(view[key])
            if self._auth_list_values.get(name) != values:
                selected = box.curselection()
                old = box.get(selected[0]) if selected else None
                box.delete(0, self._tk.END)
                for value in values:
                    box.insert(self._tk.END, value)
                if old in values:
                    box.selection_set(values.index(old))
                self._auth_list_values[name] = values
        self._auth_selection_changed()
        unknown = view["unknown_ips"]
        self._auth_unknown.configure(text="active clients with unknown MAC: " + ", ".join(unknown) if unknown else "")

    def run(self) -> None:
        """Run the Tk event loop until the window closes; call on the main thread."""
        # Tk blocks in C while waiting for events, so Python signal handlers would not
        # run until the next Tk event. Signals also wake Tk through the waker.
        self._waker.install_signal_wakeup()
        self._control.desktop_opened()
        try:
            self._render(self._control.status())
            self._root.mainloop()
        finally:
            if self._auth_executor is not None:
                self._auth_executor.shutdown(wait=True)
            if self._auth is not None:
                self._auth.remove_listener(self._on_auth)
            self._waker.restore_signal_wakeup()
            self._system_volume.close()
            del self._system_volume
            self._control.remove_listener(self._on_status)
            self._control.desktop_closed()
            self._waker.close()
            if self._image_resize_job is not None:
                self._root.after_cancel(self._image_resize_job)
                self._image_resize_job = None
            if self._timeline_job is not None:
                self._root.after_cancel(self._timeline_job)
                self._timeline_job = None
            if self._spinner_job is not None:
                self._root.after_cancel(self._spinner_job)
                self._spinner_job = None
            self._root.destroy()
            # Tk image and font destructors must run on the Tk thread.
            self._image_photos.clear()
            self._fonts = ()
            del self._name_font
            del self._base_font

    def _on_status(self, status: PlayerStatus) -> None:
        self._wake()

    def _wake(self) -> None:
        self._waker.wake()

    def _on_wake(self) -> None:
        if self._quit_requested.is_set():
            self._root.quit()
            return
        while True:
            try:
                generation, matches, error, roots = self._browse_search_results.get_nowait()
            except queue.Empty:
                break
            if generation != self._browse_search_generation:
                continue
            self._set_search_busy("file_browse", False)
            if error:
                self._browse_list.selection_clear(0, self._tk.END)
                self._browse_search_matches = []
                self._browse_search_index = -1
                self._browse_error_label.configure(text=error)
                self._update_browse_search_buttons()
            else:
                self._browse_search_matches = matches
                self._browse_search_roots = set(roots)
                self._browse_search_index = -1
                self._browse_search_move(1)
        with self._volume_lock:
            volume_update = self._volume_update
            self._volume_update = None
        if volume_update is not None and volume_update[2] == self._volume_generation:
            self._volume_percent, message, _ = volume_update
            self._volume_message.configure(text=message)
            self._draw_volume()
        try:
            delete_error = self._browse_delete_results.get_nowait()
        except queue.Empty:
            pass
        else:
            if delete_error:
                self._browse_error_label.configure(text=delete_error)
            else:
                self._browse_show(self._browse_location)
        self._render(self._control.status())

    def _render(self, status: PlayerStatus) -> None:
        self._render_auth()
        if (self._playlist_editor is not None
                and self._playlist_slot(status, self._playlist_edit_slot) != self._playlist_edit_value):
            self._finish_playlist_edit(False)
            self._control.report("Playlist changed; rename canceled")
        view = status.to_dict()
        self._playlist_duration_calculating = view["playlist_duration_calculating"]
        self._xplayer_input_active = view["xplayer_input_active"]
        self._update_spinner()
        self._timeline_status = status
        self._draw_timeline()
        if status.state == STATE_PLAYING and self._timeline_job is None:
            self._timeline_job = self._root.after(TIMELINE_UPDATE_MILLISECONDS, self._tick_timeline)
        elif status.state != STATE_PLAYING and self._timeline_job is not None:
            self._root.after_cancel(self._timeline_job)
            self._timeline_job = None
        self._name_label.configure(text=view["display_media_name"])
        self._path_label.configure(text=view["display_media_path"])
        self._player_playlist_label.configure(
            text=view["playlist_status_text"],
            font=self._name_font if view["playlist_playback_active"] else self._base_font,
        )
        self._status_label.configure(text=view["status_text"])
        self._app_status_label.configure(text=view["app_status_text"])
        self._playing_playlist_label.configure(
            text=status.playing_playlist_name or "no list selected",
        )
        playlist_name = view["playlist_name"] if status.playlist_path else "no list selected"
        cursor = "hand2" if status.playlist_path else ""
        self._playlist_name_label.configure(text=playlist_name, cursor=cursor)
        self._playlist_detail_name.configure(text=playlist_name, cursor=cursor)
        for key, slot in (("a", status.playlist_a), ("b", status.playlist_b)):
            self._playlist_slot_labels[key].configure(
                text=slot[1] if slot else "no list selected", cursor="hand2" if slot else "",
            )
        files_key = (status.playlist_path, status.playlist_files, status.playlist_revision)
        if files_key != self._playlist_files_key:
            self._playlist_files_key = files_key
            self._playlist_file_list.delete(0, self._tk.END)
            for name in view["playlist_file_names"]:
                self._playlist_file_list.insert(self._tk.END, name)
            self._reset_playlist_search("files")
        self._playlist_file_selected()
        self._playlist_detail_buttons["play_entry"].configure(
            state=self._tk.NORMAL if status.playlist_path and status.playlist_files else self._tk.DISABLED,
        )
        for action in ("randomize_order", "randomize_new"):
            self._playlist_detail_buttons[action].configure(
                state=self._tk.NORMAL if status.playlist_path else self._tk.DISABLED,
            )
        entries = status.playlists
        if entries != self._playlist_entries:
            self._playlist_entries = entries
            self._playlist_list.selection_clear(0, self._tk.END)
            self._playlist_list.delete(0, self._tk.END)
            for name, _ in entries:
                self._playlist_list.insert(self._tk.END, name)
            if not entries:
                self._playlist_list.insert(self._tk.END, "no playlists")
            self._reset_playlist_search("playlists")
        self._update_playlist_list_buttons()
        for action, button in self._record_source_buttons.items():
            active = action == "select_record_" + status.record_source
            button.configure(
                relief=self._tk.SUNKEN if active else self._tk.RAISED,
                background=COLORS["button_active_background" if active else "button_background"],
            )
        record_active = {
            "recording": "record",
            "paused": "pause_recording",
            "stopped": "stop_recording",
        }[status.record_state]
        for action in RECORD_ACTIONS:
            enabled = (
                (action == "record" and status.record_state in ("stopped", "paused"))
                or (action == "pause_recording" and status.record_state == "recording")
                or (action == "stop_recording" and status.record_state != "stopped")
            )
            self._record_buttons[action].configure(
                state=self._tk.NORMAL if enabled else self._tk.DISABLED,
                relief=self._tk.SUNKEN if action == record_active else self._tk.RAISED,
                background=COLORS[
                    "button_active_background" if action == record_active else "button_background"
                ],
            )
        displayed_record_path = (
            "" if status.record_path == self._dismissed_record_path else status.record_path
        )
        self._record_path_label.configure(text=displayed_record_path)
        self._record_buttons["done_recording"].configure(
            state=self._tk.NORMAL if (
                status.record_successful and status.record_state == "stopped"
            ) else self._tk.DISABLED,
        )
        for action, button in self._xplayer_buttons.items():
            player = action.removeprefix("select_")
            active = status.xplayer_selected == player
            button.configure(
                relief=self._tk.SUNKEN if active else self._tk.RAISED,
                background=COLORS[
                    "button_active_background" if active else "button_background"
                ],
            )
            availability = getattr(status, player + "_availability")
            self._xplayer_status_labels[action].configure(text=availability)
        xplayer_ready = (
            status.xplayer_selected is not None
            and getattr(status, status.xplayer_selected + "_availability") == "available"
        )
        for action, button in self._xplayer_control_buttons.items():
            active = (
                action == "xplayer_play" and status.xplayer_playback_state == "playing"
                or action == "xplayer_pause" and status.xplayer_playback_state == "paused"
            )
            enabled = xplayer_ready and action != "xplayer_stop" and (
                action == "xplayer_play" and status.xplayer_playback_state == "paused"
                or action == "xplayer_pause" and status.xplayer_playback_state == "playing"
                or action == "xplayer_record"
                and status.xplayer_selected == "xplayer1"
                and status.record_state == "stopped"
                and not status.xplayer_input_active
            )
            button.configure(
                state=self._tk.NORMAL if enabled else self._tk.DISABLED,
                relief=self._tk.SUNKEN if active else self._tk.RAISED,
                background=COLORS[
                    "button_active_background" if active else "button_background"
                ],
            )
        self._xplayer_recorded_path.set(status.xplayer_recorded_path)
        trim_ready = bool(status.xplayer_recorded_path and status.xplayer_waveforms and not status.xplayer_trim_busy)
        self._xplayer_trim_buttons["xplayer_trim_play"].configure(
            state=self._tk.NORMAL if trim_ready else self._tk.DISABLED,
        )
        for action, amount in (
            ("xplayer_left_trim_1", status.xplayer_left_trim_seconds),
            ("xplayer_right_trim_1", status.xplayer_right_trim_seconds),
            ("xplayer_left_trim_2", status.xplayer_left_trim_2_seconds),
            ("xplayer_right_trim_2", status.xplayer_right_trim_2_seconds),
        ):
            enabled = trim_ready and amount is not None and 0 < amount < status.xplayer_record_duration_seconds
            self._xplayer_trim_buttons[action].configure(state=self._tk.NORMAL if enabled else self._tk.DISABLED)
        render_key = (
            status.xplayer_waveforms, status.xplayer_left_trim_seconds, status.xplayer_right_trim_seconds,
            status.xplayer_left_trim_2_seconds, status.xplayer_right_trim_2_seconds,
            status.xplayer_record_duration_seconds, status.xplayer_waveform_seconds,
        )
        if render_key != self._xplayer_waveform_render_key:
            self._xplayer_waveform_render_key = render_key
            for index, canvas in enumerate(self._xplayer_waveform_canvases):
                canvas.delete("all")
                if index < len(status.xplayer_waveforms):
                    for x, amplitude in enumerate(status.xplayer_waveforms[index]):
                        height = amplitude * 31
                        canvas.create_line(x, 32 - height, x, 32 + height, fill=COLORS["timeline"])
                    amounts = (
                        (status.xplayer_left_trim_seconds, status.xplayer_left_trim_2_seconds) if index == 0
                        else (status.xplayer_right_trim_seconds, status.xplayer_right_trim_2_seconds)
                    )
                    for amount in amounts:
                        if amount is not None and status.xplayer_waveform_seconds > 0:
                            seconds = amount if index == 0 else (
                                min(status.xplayer_record_duration_seconds, status.xplayer_waveform_seconds) - amount
                            )
                            x = max(0, min(127, round(seconds / status.xplayer_waveform_seconds * 128)))
                            canvas.create_line(x, 0, x, 64, fill="#ff0000")
        if status.xplayer_preview_data_url != self._xplayer_preview_data:
            self._xplayer_preview_data = status.xplayer_preview_data_url
            self._xplayer_preview_photo = None
            if self._xplayer_preview_data.startswith("data:image/png;base64,"):
                self._xplayer_preview_photo = self._tk.PhotoImage(
                    data=self._xplayer_preview_data.partition(",")[2],
                    master=self._root,
                )
            self._xplayer_preview_label.configure(image=self._xplayer_preview_photo or "")
        state = (
            status.xplayer1_state if status.xplayer_selected == "xplayer1"
            else "unknown"
        )
        self._xplayer_window_state_label.configure(text=f"state: {state}")
        for action, button in self._buttons.items():
            active = action == view["active_control"] or view["toggles"].get(action, False)
            enabled = not (
                action == "prev" and not view["playlist_previous_available"]
                or action == "next" and not view["playlist_next_available"]
            )
            button.configure(
                state=self._tk.NORMAL if enabled else self._tk.DISABLED,
                relief=self._tk.SUNKEN if active else self._tk.RAISED,
                background=COLORS["button_active_background" if active else "button_background"],
            )
        self._xplayer_search_entry.configure(
            state=self._tk.NORMAL if status.xplayer_search_available else self._tk.DISABLED,
        )
        if status.xplayer_search_clear_revision != self._xplayer_search_clear_revision:
            self._xplayer_search_clear_revision = status.xplayer_search_clear_revision
            original_state = str(self._xplayer_search_entry["state"])
            self._xplayer_search_entry.configure(state=self._tk.NORMAL)
            self._xplayer_search_entry.delete(0, self._tk.END)
            self._xplayer_search_entry.configure(state=original_state)
        if view["web_url"] != self._web_url:
            self._web_url = view["web_url"]
            self._web_url_label.configure(text=self._web_url)
            if self._web_url:
                # Packed from the right edge after the buttons: link, copy, quit, quit all.
                self._copy_button.pack(side=self._tk.RIGHT, padx=(6, 0))
                self._web_url_label.pack(side=self._tk.RIGHT, padx=(6, 0))
            else:
                self._web_url_label.pack_forget()
                self._copy_button.pack_forget()

    def _copy_web_url(self) -> None:
        """Copy the web interface address to every clipboard."""
        url = self._web_url
        if not url:
            return
        root = self._root
        if root.tk.call("tk", "windowingsystem") == "x11":
            # The root window owns every selection, so destroying it on close hands them back.
            # Tk's clipboard command uses a hidden window that outlives the root, leaving
            # CLIPBOARD owned by an interface that no longer answers pastes.
            for selection in X11_SELECTIONS:
                root.selection_handle(
                    lambda offset, length, text=url: text[int(offset) : int(offset) + int(length)],
                    selection=selection,
                )
                root.selection_own(selection=selection)
        else:
            root.clipboard_clear()
            root.clipboard_append(url)
        self._copy_button.configure(text=BUTTON_LABELS["copied"])
        if self._copy_feedback_job is not None:
            root.after_cancel(self._copy_feedback_job)
        self._copy_feedback_job = root.after(COPIED_FEEDBACK_MILLISECONDS, self._end_copy_feedback)

    def _end_copy_feedback(self) -> None:
        self._copy_feedback_job = None
        self._copy_button.configure(text=BUTTON_LABELS["copy_url"])

    def _open_web_interface(self) -> None:
        """Open a new web interface in a browser tab."""
        import webbrowser

        url = self._web_url
        if url:
            # Some browsers start in the foreground; keep the Tk loop responsive.
            threading.Thread(target=webbrowser.open_new_tab, args=(url,), name="OpenBrowser", daemon=True).start()
