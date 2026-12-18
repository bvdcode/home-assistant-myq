"""Local keypad diagnostics shared by Home Assistant entities."""

import time
from dataclasses import dataclass

from ._vendor.myqcloud import KeypadPower


@dataclass(slots=True)
class KeypadState:
    """Shared by the camera, diagnostic entities and explicit user actions."""

    power: KeypadPower | None = None
    phase: str = "idle"
    transport: str = "idle"
    last_transport: str | None = None
    active_consumers: int = 0
    session_active: bool = False
    session_errors: int = 0
    credential_renewals: int = 0
    first_frame_seconds: float | None = None
    last_error: str | None = None
    last_failure: str | None = None
    failure_at: float | None = None

    def stream_event(self, event: str, value: str | float | int | None) -> None:
        """Apply a shared-session notification to the cached diagnostics."""
        if event == "start":
            self.phase = "connecting"
            self.transport = "unknown"
            self.session_active = False
            self.last_error = None
            self.first_frame_seconds = None
        elif event == "first_frame" and isinstance(value, float):
            self.first_frame_seconds = value
            self.phase = "streaming"
            self.session_active = True
        elif event == "transport" and isinstance(value, str):
            self.transport = self.last_transport = value
        elif event == "consumers" and isinstance(value, int):
            self.active_consumers = value
        elif event == "error" and isinstance(value, str) and self.last_error is None:
            self.session_active = False
            self.phase = "error"
            self.transport = "idle"
            self.last_failure = self.last_error = value
            self.failure_at = time.time()
            self.session_errors += 1
        elif event == "end":
            self.transport = "idle"
            self.session_active = False
            if self.last_error is None:
                self.phase = "idle"
