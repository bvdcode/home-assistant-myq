"""Keep camera startup deadlines active until a live segment arrives."""

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import cast
from unittest.mock import AsyncMock, MagicMock, patch

from homeassistant.components.camera.prefs import DynamicStreamSettings
from homeassistant.components.stream import Stream
from homeassistant.components.stream.const import HLS_PROVIDER, RECORDER_PROVIDER
from homeassistant.core import HomeAssistant

from custom_components.myq.camera_startup import StreamStartup


def _segment(sequence: int, stream_id: int) -> MagicMock:
    return MagicMock(sequence=sequence, stream_id=stream_id)


def _stream(hass: HomeAssistant, hls: MagicMock, recorder: MagicMock) -> Stream:
    hls.name = HLS_PROVIDER
    recorder.name = RECORDER_PROVIDER
    stream = MagicMock(
        hass=hass,
        available=True,
        dynamic_stream_settings=DynamicStreamSettings(),
        outputs=MagicMock(return_value={HLS_PROVIDER: hls, RECORDER_PROVIDER: recorder}),
    )
    return cast(Stream, stream)


async def test_lookback_segments_do_not_complete_recorder_startup(
    hass: HomeAssistant,
) -> None:
    hls = MagicMock(name=HLS_PROVIDER, last_sequence=10)
    hls.last_segment = _segment(10, 7)
    recorder = MagicMock(name=RECORDER_PROVIDER, idle=False, last_segment=None)
    stream = _stream(hass, hls, recorder)
    cancel = MagicMock()

    with patch("custom_components.myq.camera_startup.async_call_later", return_value=cancel):
        startup = StreamStartup()
        startup.check(stream)
        recorder.last_segment = _segment(9, 7)
        startup.check(stream)
        cancel.assert_not_called()
        recorder.last_segment = _segment(11, 7)
        startup.check(stream)

    cancel.assert_called_once_with()


async def test_startup_expiry_removes_recorder_after_only_lookback(
    hass: HomeAssistant,
) -> None:
    hls = MagicMock(name=HLS_PROVIDER, last_sequence=10)
    hls.last_segment = _segment(10, 7)
    recorder = MagicMock(name=RECORDER_PROVIDER, idle=False, last_segment=None)
    stream = _stream(hass, hls, recorder)
    stream_mock = cast(MagicMock, stream)
    stream_mock.remove_provider = AsyncMock()
    callbacks: list[Callable[[datetime], Awaitable[None]]] = []
    cancel = MagicMock()

    def schedule(
        _hass: HomeAssistant,
        _delay: float,
        callback: Callable[[datetime], Awaitable[None]],
    ) -> MagicMock:
        callbacks.append(callback)
        return cancel

    with patch("custom_components.myq.camera_startup.async_call_later", side_effect=schedule):
        startup = StreamStartup()
        startup.check(stream)
        recorder.last_segment = _segment(9, 7)
        await callbacks[0](datetime.now(UTC))

    stream_mock.remove_provider.assert_any_await(hls)
    stream_mock.remove_provider.assert_any_await(recorder)
