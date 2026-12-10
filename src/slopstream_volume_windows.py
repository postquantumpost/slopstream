"""Event-driven control of the desktop's default Core Audio output (Windows).

Import DesktopVolume through slopstream_volume, which selects the
implementation matching the running operating system.

Uses pycaw (Core Audio through COM). Volume change notifications arrive on a
COM thread and only set an event; every Core Audio call happens on the one
worker thread, which also delivers the change callback.
"""

from __future__ import annotations

import threading
from collections.abc import Callable

from slopstream_common import log


class DesktopVolume:
    """Track and adjust the default output without blocking the Tk thread."""

    def __init__(self, on_change: Callable[[int | None, str, int], None]) -> None:
        self._on_change = on_change
        self._lock = threading.Lock()
        self._pending_percent: int | None = None
        self._generation = 0
        self._stopping = False
        self._wake_event = threading.Event()
        self._thread = threading.Thread(target=self._run, name="DesktopVolume", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def set(self, percent: int) -> int:
        with self._lock:
            self._generation += 1
            self._pending_percent = max(0, min(100, percent))
            generation = self._generation
        self._wake_event.set()
        return generation

    def close(self) -> None:
        with self._lock:
            self._stopping = True
        self._wake_event.set()
        self._thread.join()

    def _report_unavailable(self, error: object, generation: int) -> None:
        message = f"Desktop volume unavailable: {error}"
        log.warning("%s", message)
        self._on_change(None, message, generation)

    def _refresh(self, endpoint_volume: object, percent: int | None, generation: int) -> bool:
        """Apply a pending volume and report the current one; False when Core Audio failed."""
        from comtypes import COMError

        try:
            if percent is not None:
                endpoint_volume.SetMasterVolumeLevelScalar(percent / 100.0, None)
                if endpoint_volume.GetMute():
                    endpoint_volume.SetMute(0, None)
            muted = bool(endpoint_volume.GetMute())
            scalar = endpoint_volume.GetMasterVolumeLevelScalar()  # 0.0 to 1.0
            value = 0 if muted else min(100, max(0, round(scalar * 100)))
            self._on_change(value, "", generation)
            return True
        except (OSError, COMError, ValueError) as error:
            self._report_unavailable(error, generation)
            return False

    def _run(self) -> None:
        # Imported lazily so a missing pycaw degrades to "volume unavailable"
        # instead of keeping the desktop interface from opening.
        try:
            import comtypes
            from comtypes import COMError
            from pycaw.callbacks import AudioEndpointVolumeCallback
            from pycaw.pycaw import AudioUtilities
        except (ImportError, OSError) as error:
            self._report_unavailable(error, 0)
            return

        wake_event = self._wake_event

        class _ChangeCallback(AudioEndpointVolumeCallback):
            """Runs on a COM thread; only wakes the worker, never touches Core Audio."""

            def on_notify(
                self, new_volume: float, new_mute: int, event_context: object,
                channels: int, channel_volumes: list,
            ) -> None:
                wake_event.set()

        comtypes.CoInitialize()
        endpoint_volume = None
        callback = None
        try:
            try:
                endpoint_volume = AudioUtilities.GetSpeakers().EndpointVolume
                callback = _ChangeCallback()
                endpoint_volume.RegisterControlChangeNotify(callback)
            except (OSError, COMError, ValueError) as error:
                self._report_unavailable(error, 0)
                return
            if not self._refresh(endpoint_volume, None, 0):
                return
            while True:
                self._wake_event.wait()  # a change notification or a set()/close() call
                self._wake_event.clear()
                with self._lock:
                    if self._stopping:
                        return
                    percent = self._pending_percent
                    self._pending_percent = None
                    generation = self._generation
                if not self._refresh(endpoint_volume, percent, generation):
                    return
        finally:
            if endpoint_volume is not None and callback is not None:
                try:
                    endpoint_volume.UnregisterControlChangeNotify(callback)
                except (OSError, COMError):
                    pass
            comtypes.CoUninitialize()
