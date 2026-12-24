"""Operating system detection and selection of the platform specific helpers.

Every operating system specific mechanism lives in utils_linux.py or
utils_windows.py; this module picks the right one at import time and
re-exports a single portable interface:

    lock_file / unlock_file      exclusive interprocess file locks
    PROCESS_SUSPEND_SUPPORTED    whether a player process can be frozen in place
    NO_CONSOLE_WINDOW            subprocess creation flag for background tools
    suspend_process / resume_process
    TkWaker                      wakes the Tk event loop from any thread
"""

from __future__ import annotations

import os
import platform

IS_WINDOWS = os.name == "nt"

if IS_WINDOWS:
    import utils_windows as _platform
else:
    import utils_linux as _platform

PROCESS_SUSPEND_SUPPORTED = _platform.PROCESS_SUSPEND_SUPPORTED
NO_CONSOLE_WINDOW = _platform.NO_CONSOLE_WINDOW
neighbor_mac = _platform.neighbor_mac
recording_input_arguments = _platform.recording_input_arguments
desktop_windows = _platform.desktop_windows
desktop_window_image = _platform.desktop_window_image
click_desktop_window = _platform.click_desktop_window
type_desktop_window = _platform.type_desktop_window
dismiss_desktop_window = _platform.dismiss_desktop_window
lock_file = _platform.lock_file
unlock_file = _platform.unlock_file
suspend_process = _platform.suspend_process
resume_process = _platform.resume_process
TkWaker = _platform.TkWaker


def os_description() -> str:
    """A short human readable description of the running operating system."""
    return f"{platform.system()} {platform.release()} ({platform.machine()})"
