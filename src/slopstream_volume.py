"""Event-driven control of the desktop's default audio output.

The implementation is operating system specific and selected here:
Linux uses PulseAudio's pactl, Windows uses the Core Audio API through pycaw.
Both expose the same DesktopVolume class.
"""

from __future__ import annotations

from utils_os import IS_WINDOWS

if IS_WINDOWS:
    from slopstream_volume_windows import DesktopVolume
else:
    from slopstream_volume_linux import DesktopVolume

__all__ = ["DesktopVolume"]
