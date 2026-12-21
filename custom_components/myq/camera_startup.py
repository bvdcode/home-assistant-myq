"""Bound the wait for a camera's first segment independently of playback duration."""

from collections.abc import Callable
from datetime import datetime

from homeassistant.components.stream import Stream
from homeassistant.components.stream.const import (
    HLS_PROVIDER,
    OUTPUT_STARTUP_TIMEOUT,
    RECORDER_PROVIDER,
)
from homeassistant.components.stream.core import StreamOutput
from homeassistant.helpers.event import async_call_later


class StreamStartup:
    """Track each output until Home Assistant starts its own timer on the first segment."""

    def __init__(self) -> None:
        self._timers: dict[StreamOutput, Callable[[], None]] = {}
        self._live_markers: dict[StreamOutput, tuple[int, int] | None] = {}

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
            self._timers.pop(output)()
            self._live_markers.pop(output, None)
        for output in pending - self._timers.keys():
            self._watch(stream, output, hls)
        return bool(outputs) or (preload and not stream.available)

    def cancel(self) -> None:
        """Disarm deadlines before the stream is detached."""
        for cancel in self._timers.values():
            cancel()
        self._timers.clear()
        self._live_markers.clear()

    def _has_live_segment(self, output: StreamOutput) -> bool:
        segment = output.last_segment
        if segment is None:
            return False
        if output.name != RECORDER_PROVIDER:
            return True
        marker = self._live_markers.get(output)
        return marker is None or segment.stream_id != marker[0] or segment.sequence > marker[1]

    def _watch(self, stream: Stream, output: StreamOutput, hls: StreamOutput | None) -> None:
        initial_sequence = hls.last_sequence if hls is not None else None
        marker = None
        if hls is not None and (segment := hls.last_segment) is not None:
            marker = (segment.stream_id, segment.sequence)
        self._live_markers[output] = marker

        async def expire(_now: datetime) -> None:
            if self._timers.get(output) is not cancel:
                return
            del self._timers[output]
            current = stream.outputs()
            if output not in current.values() or self._has_live_segment(output) or output.idle:
                self._live_markers.pop(output, None)
                return
            self._live_markers.pop(output, None)
            preload = stream.dynamic_stream_settings.preload_stream
            if output.name == HLS_PROVIDER and preload:
                return
            if (
                output.name == RECORDER_PROVIDER
                and hls is not None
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
        self._timers[output] = cancel
