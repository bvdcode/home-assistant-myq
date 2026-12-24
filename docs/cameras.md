# MyQ cameras

An attached camera appears on its opener's device page. A standalone camera
gets its own device with its MyQ name. You can also add an account that has
only cameras. Check the camera entity's `camera_serial_prefix` attribute to
identify its generation.

## Snapshots and live video

For garage cameras, Home Assistant requests snapshots from the Tend cloud on
demand. All viewers share the same image for 30 seconds.

TC cameras also support experimental live H.264 video through Home Assistant's
`stream` integration or its built-in go2rtc. Other generations offer snapshots
only. For a powered garage camera, see [using the stream in Frigate](frigate.md).

Viewers share one camera session. On garage cameras it closes 60 seconds after
the last viewer disconnects. Opening the camera in the myQ app at the same time
can interrupt playback. Cloud recordings cannot be retrieved through the integration.

If playback fails, check the Home Assistant logs for
`TC camera live video unavailable`. HLS can fail before this message appears.
In the MyQ integration menu, select **Enable debug logging**, reproduce the
problem, then disable debug logging. Search the downloaded log for
`MyQ camera stream startup failed`. If you use **Preload camera stream**,
also check for `Camera startup failed`.

Standalone camera playback and recovery after a network interruption still
require device validation.

## Live audio

The default **Camera** entity plays video only. For sound, open the device
page for your opener or standalone TC camera, expand the disabled entities
and enable **Camera with audio**. Open that entity's live view or add
it to your dashboard. If the player is muted, select **Unmute**.

If you use [Frigate](frigate.md), open the original **Camera** in WebRTC
once after enabling audio. This refreshes the go2rtc stream Frigate uses.
**Camera with audio** registers a separate stream.

Both entities share one camera session and the same snapshot. Audio is
experimental and requires a TC camera with G.711 µ-law support.

If Home Assistant uses HLS, for example on a mobile network, you can still
hear the camera with a short delay. Home Assistant's FFmpeg converts audio
to AAC locally and copies the video without re-encoding it. Recordings made
from **Camera with audio** also include sound. Use **Camera** for silent
recordings.

Talking requires WebRTC through go2rtc. If you only get HLS away from home,
a [TURN relay](https://www.home-assistant.io/integrations/web_rtc/) can help
WebRTC connect. Keep the original camera orientation for WebRTC audio.
Rotating, flipping or mirroring the image in Home Assistant can remove the
audio tracks from the WebRTC stream.

To speak through the camera, enable **Two-way audio** under **Settings → System
→ Labs** in Home Assistant 2026.11 or later. Open **Camera with audio**,
select **Start talking** and allow microphone access. In a browser, use HTTPS.
See [Home Assistant's two-way audio guide](https://www.home-assistant.io/integrations/camera/#two-way-audio).

The camera connection can use a relay. The integration sends microphone audio
over that connection without additional encryption. To keep media on your
network, [restrict video and audio to the LAN](#restrict-camera-video-and-audio-to-the-lan).

## Video Keypad doorbell

Enable call notifications for the Video Keypad in the myQ app. In Home
Assistant, look for **Doorbell** on the same device as the keypad camera.
Use its `ring` event to trigger an automation when a visitor presses the call
button.

This feature is experimental. It relies on incoming call notifications.
Receiving a call does not wake the camera or refresh the preview.

### Send a notification when someone rings

Paste this example into the automation YAML editor and replace
`event.garage_video_keypad_doorbell` with your **Doorbell** entity ID.

```yaml
alias: Garage doorbell notification
triggers:
  - trigger: state
    entity_id: event.garage_video_keypad_doorbell
    not_from: unavailable
    not_to:
      - unavailable
      - unknown
conditions:
  - condition: template
    value_template: >-
      {{ trigger.from_state is not none
         and trigger.to_state is not none
         and trigger.to_state.attributes.get('event_type') == 'ring' }}
actions:
  - action: persistent_notification.create
    data:
      title: Garage doorbell
      message: Someone is at the garage door.
```

Each ring updates the entity's timestamp. Using that state as the trigger
lets the automation run on consecutive presses even when `event_type`
stays `ring`. Checking for a previous state prevents a notification when
Home Assistant restores the last ring at startup.

## Video Keypad previews and battery

The Video Keypad saves a frame locally during live viewing. Its dashboard
preview uses that frame even after an integration reload or a Home Assistant
restart. Open live view once to get the first preview. The **Snapshot time**
sensor and the `preview_updated` attribute show when it was captured.

Leave **Preload camera stream** off on a battery keypad. Live viewing draws
power and uses cloud signaling. The keypad session closes after 20 seconds
without a consumer, but Home Assistant's stream worker can stay connected
after you close the dashboard.

## Restrict camera video and audio to the LAN

Under **Settings → Devices & services → MyQ → Configure**, enable **Keep live
video and audio on the local network**. This limits live video, camera audio
and microphone audio to the camera's private IPv4 address. If Home Assistant
cannot reach that address, live playback is unavailable.

The option is off by default. Changing it reloads the integration and closes
active camera sessions. MyQ still handles authorization, connection setup and
cloud snapshots. The camera can still upload video independently.
