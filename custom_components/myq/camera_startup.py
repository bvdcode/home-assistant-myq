"""Bound the wait for a camera's first segment independently of playback duration."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

from homeassistant.components.stream import Stream
from homeassistant.components.stream.const import (
    HLS_PROVIDER,
    OUTPUT_STARTUP_TIMEOUT,
    RECORDER_PROVIDER,
)
from homeassistant.components.stream.core import StreamOutput
from homeassistant.helpers.event import async_call_later


@dataclass(frozen=True, slots=True)
class _StartupDeadline:
    cancel: Callable[[], None]
    lookback: tuple[int, int] | None


class StreamStartup:
    """Track each output until Home Assistant starts its own timer on the first segment."""

    def __init__(self) -> None:
        self._timers: dict[StreamOutput, _StartupDeadline] = {}

    def check(self, stream: Stream) -> bool:
        """Watch new consumers without extending their deadlines on worker retries."""
        outputs = stream.outputs()
        preload = stream.dynamic_stream_settings.preload_stream
        hls = outputs.get(HLS_PROVIDER)
        pending = {
            output
            for name, output in outputs.items()
            if name in (HLS_PROVIDER, RECORDER_PROVIDER)
            and not (name == HLS_PROVIDER and preload)
            and not output.idle
            and not self._has_live_segment(output)
        }
        for output in self._timers.keys() - pending:
            self._timers.pop(output).cancel()
        for output in pending - self._timers.keys():
            self._watch(stream, output, hls if output.name == RECORDER_PROVIDER else None)
        return bool(outputs) or (preload and not stream.available)

    def cancel(self) -> None:
        """Disarm deadlines before the stream is detached."""
        for deadline in self._timers.values():
            deadline.cancel()
        self._timers.clear()

    def _has_live_segment(self, output: StreamOutput) -> bool:
        segment = output.last_segment
        if segment is None:
            return False
        timer = self._timers.get(output)
        marker = timer.lookback if timer is not None else None
        return marker is None or segment.stream_id != marker[0] or segment.sequence > marker[1]

    def _watch(self, stream: Stream, output: StreamOutput, hls: StreamOutput | None) -> None:
        initial_sequence = hls.last_sequence if hls is not None else None
        last = hls.last_segment if hls is not None else None
        marker = (last.stream_id, last.sequence) if last is not None else None

        async def expire(_now: datetime) -> None:
            timer = self._timers.get(output)
            if timer is None or timer.cancel is not cancel:
                return
            started = self._has_live_segment(output)
            del self._timers[output]
            current = stream.outputs()
            if output not in current.values() or started or output.idle:
                return
            preload = stream.dynamic_stream_settings.preload_stream
            if output.name == HLS_PROVIDER and preload:
                return
            if (
                hls is not None
                and current.get(HLS_PROVIDER) is hls
                and initial_sequence is not None
                and hls.last_sequence <= initial_sequence
            ):
                # HA waits on HLS for lookback before it reads the recorder. Keep the
                # worker running while replacing the stalled buffer for preload.
                await stream.remove_provider(hls)
                if preload:
                    stream.add_provider(HLS_PROVIDER)
            await stream.remove_provider(output)

        cancel = async_call_later(stream.hass, OUTPUT_STARTUP_TIMEOUT, expire)
        self._timers[output] = _StartupDeadline(cancel, marker)
