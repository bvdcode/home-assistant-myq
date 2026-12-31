# Changelog

<!-- version list -->

## v0.2.39 (2026-12-31)

Stop push notifications promptly when the integration unloads

- Update myqcloud to stop waiting for Google to confirm the closed connection
- Reload the integration without the 10-second delay and unload warning


## v0.2.38 (2026-12-30)

Restore push updates faster and fix door history edge cases

- Reset the push reconnect delay after a successful connection
- Keep increasing the delay while the connection or myQ registration fails
- Do not publish old door history after a failed read
- Stop door history completely when the integration unloads
- Move door history and camera model handling out of the coordinator
- Add tests for push reconnects and door history failures


## v0.2.37 (2026-12-30)

Update tendcam for standard RTSP audio (#59)

- Pin tendcam to 1.0.1
- Restrict FFmpeg RTSP input to video

Co-authored-by: JQuantAnalytics <115501859+JQuantAnalytics@users.noreply.github.com>


## v0.2.36 (2026-12-28)

Add the published myqcloud diagnostic fix

- Pin Home Assistant to myqcloud commit 68316dd901f58865ce5213f46981b23837863700
- Keep test requirements aligned with the integration dependency
- Include privacy-preserving normalized door-state hints for ignored push notifications


## v0.2.35 (2026-12-28)

Add diagnostics for unrecognized myQ push notifications

- Add privacy-preserving DEBUG summaries for unsupported push schemas
- Pin the updated myqcloud decoder and document the logger configuration
- Simplify authentication transitions and inventory error handling


## v0.2.34 (2026-12-25)

Add myQ door history to Home Assistant Activity

- Show who operated the door and how, with filters for the cover and device
- Restore the last action after restarts without replaying events
- Retry delayed history per account and combine duplicate notifications
- Explain how to find the browser sign-in callback in Chrome in the README and all 16 translations
- Add regression tests for Activity, delayed events and restarts


## v0.2.33 (2026-12-24)

Add one-way audio to myQ camera streams over HLS

- Enable listening over HLS and include camera audio in recordings
- Convert audio to AAC locally while copying H.264 video without re-encoding
- Share one camera session with two-way WebRTC and preserve timing across audio gaps
- Keep other cameras preloading when FFmpeg is unavailable
- Document audio playback and recording requirements


## v0.2.32 (2026-12-24)

Support the new myQ sign-in flow and add Home Assistant examples

- Complete automatic sign-in after MFA on the myQ SignInComplete page
- Add a door history dashboard card and a Video Keypad doorbell automation
- Explain gate detection, lighting controls and door state triggers


## v0.2.31 (2026-12-23)

Add myQ door history events and activation source updates

- Update the activation source sensor from myQ History and preserve the myq_app state
- Emit Home Assistant events for new door history entries
- Document door history and add regression tests


## v0.2.30 (2026-12-23)

Fix per-account myQ history refresh retries

- Process history results independently per account
- Stop retrying authorization failures
- Add bounded retries for transient history errors
- Add regression tests


## v0.2.29 (2026-12-22)

Improve named-door push notifications and package integration

- Recognize open, closed and stopped states in consolidated alerts with custom opener names.
- Update myqcloud to 639d321 and tendcam to 1.0.0.


## v0.2.28 (2026-12-22)

Add live TC camera video and audio support

- Use the external Tendcam package for TC video, optional camera audio and two-way audio
- Load myqcloud from its pinned GitHub revision
- Add reconnect, retry and shared Video Keypad wake reuse
- Add HLS first-segment deadlines, recording startup deadlines, stalled recording cleanup and late playback cancellation
- Rework camera discovery, polling, physical replacement, removal, entity rebinding and preload restoration
- Preserve camera models, previews, diagnostics and snapshot timestamps
- Reconcile door push events with inventory request snapshots
- Remove local bundled client sources and bundling workflows
- Expand regression coverage and update camera documentation, translations and test dependencies


## v0.2.27 (2026-12-18)

Extract the myQ cloud client into a separate library

- Move authentication, device discovery, commands and push notifications to myqcloud.
- Bundle a pinned version of myqcloud with the integration during release builds.
- Preserve existing device behavior and update scheduling.


## v0.2.26 (2026-12-14)

Add Video Keypad doorbell events

- Expose the Video Keypad call button as a doorbell event for Home Assistant automations.
- Receive calls through myQ push notifications without waking the camera or polling for events.
- Match calls to the correct keypad across shared accounts and ignore duplicate or stale notifications.
- Document how to enable call notifications and use the ring event.


## v0.2.25 (2026-12-14)

Improve garage door push updates and detect gate openers

- Handle consolidated push notifications for garage door openers paired with a Video Keypad.
- Prevent incorrect door state updates from unrelated notifications and ambiguous device matches.
- Automatically identify gate openers and display them as gates in Home Assistant.
- Add localized gate names in all supported languages.


## v0.2.24 (2026-12-02)

Add push updates for garage doors

- Receive garage door state updates through Firebase push.
- Document how to enable immediate open and close notifications.
- Add the backup verification workaround to browser sign-in guidance.


## v0.2.23 (2026-12-01)

Fix Work Light discovery and camera option reloads

- Show Work Light controls only for cameras identified by myQ as Work Light devices.
- Read the switch state from the camera and keep the opener lamp sensor independent.
- Toggle Work Light using the camera's latest reported state.
- Reload the integration through Home Assistant when the camera transport policy changes.


## v0.2.22 (2026-11-30)

Add debug logging for myQ device discovery

- Log the full /Devices response at DEBUG during device refreshes


## v0.2.21 (2026-11-30)

Add garage work light diagnostics

- Log the camera's reported light types and switch states when the work light control is used
- Log when a settings update is attempted and when myQ rejects an unsupported operation
- Document how to compare camera light states with the wall control


## v0.2.20 (2026-11-29)

Add garage opener work light control

- Add a Home Assistant light entity that sends on/off commands through the attached camera when it supports Worklight.


## v0.2.19 (2026-11-28)

Prevent unnecessary myQ reauthentication

- Treat HTTP 403 on optional opener settings as a setting access denial.


## v0.2.18 (2026-11-28)

Add opener settings and improve sign-in error handling

- Expose auto-close and light timers, remote lockout and motion-activated lighting on supported openers
- Confirm setting changes and resume missed settings checks when an opener comes back online
- Distinguish sign-in denial from browser verification and handle expired credentials during settings updates
- Separate video frame assembly from RTP statistics
- Document garage door polling, camera streaming and Frigate RTSP setup and recovery


## v0.2.17 (2026-11-18)

Reduce camera overhead and separate keypad diagnostics

- Limit passive preview decoding while preserving the latest frame
- Share failed camera preparation cooldowns across viewers
- Separate keypad diagnostics and cache lifecycle from device polling
- Add regression coverage for throttling, retries and cleanup


## v0.2.16 (2026-11-18)

Add light controls and improve Video Keypad support

- Add standalone MyQ light discovery, on/off controls, and light-only account setup
- Wake sleeping Video Keypads and share live video sessions
- Persist passive keypad previews and complete snapshot-time translations
- Handle request timeouts and clean up preloaded camera streams
- Refresh WebRTC providers after camera recovery
- Update light-control translations and documentation


## v0.2.15 (2026-11-16)

Add Video Keypad diagnostics and manual power refresh

- Expose cached battery, power mode and shared video session diagnostics.
- Add manual power refresh with persistent caching, expiry and shutdown cleanup.
- Complete diagnostic translations across all 16 supported languages.
- Add regression coverage for diagnostics, session lifecycle and localization.
- Simplify contribution and security documentation.


## v0.2.14 (2026-11-16)

Improve localization and integration maintainability

- Add Ukrainian, Finnish and Norwegian Bokmål, with 16 complete translations.
- Localize errors, sensor states and cycle units.
- Simplify camera transport and stream handling, and enforce source checks.
- Close sign-in sessions when configuration flows are dismissed.
- Define contribution scope and review requirements.


## v0.2.13 (2026-11-12)

Fix live video selection for attached cameras

- Resolve cameras by their exact destination when no opener matches.
- Request camera aliases only when needed, with a five-second timeout.
- Add regression coverage for camera selection, timeouts, and session cleanup.


## v0.2.12 (2026-11-12)

Add optional LAN-only camera video

- Add a setting that restricts live video to the camera's private LAN address and negotiated UDP ports.
- Keep the setting disabled by default and reload the integration when it changes.
- Translate the camera video setting into all 13 supported languages.


## v0.2.11 (2026-11-08)

Reduce MyQ cloud request volume
- Cache account discovery for 15 minutes and poll device state every 2 minutes.
- Share camera snapshots across viewers for 30 seconds.
- Honor service retry delays and back off failed background updates.
- Preserve immediate garage movement feedback and fast polling after commands.


## v0.2.10 (2026-11-06)

Add standalone MyQ camera support

- Discover standalone cameras, including myQ Video Keypad, and allow accounts without garage doors.
- Add separate camera devices with snapshots and experimental TC live video.
- Select video streams by exact camera identity and reject ambiguous matches.
- Update setup translations, camera documentation, and regression tests.
- Highlight project support at the top of the README.


## v0.2.9 (2026-11-02)

Preserve garage movement feedback during delayed starts

• Keep Opening and Closing visible while MyQ still reports the original door state, including the warning delay before closing.
• Use confirmed MyQ states once the status changes, with the existing error handling and 60-second timeout.
• Verify repeated unchanged responses in coordinator and Home Assistant scheduling tests.


## v0.2.8 (2026-11-02)

Camera support and improved garage door feedback

• Added attached camera snapshots and experimental TC live video with shared streams and automatic session cleanup.
• Fixed RTP sequence rollover handling for late packets.
• Added immediate Opening/Closing feedback when polling is enabled, keeping it when the first status response still reports the previous state.
• Added polling at intervals of 1, 2, 3, 4 and then 5 seconds for 30–60 seconds, restarting the sequence and window for each new command.
• Added camera labels and duplicate-account setup messages in all 13 languages.
• Enabled validation on develop and switched release versioning to GitVersion.


## v0.2.7 (2026-10-30)

### Bug Fixes

- Update links after repository rename
  ([`5de8929`](https://github.com/bvdcode/home-assistant-myq/commit/5de89294e26bb7b4949de691f8a7d9568a228ed8))

### Features

- **translations**: Add eleven languages with translation validation
  ([#8](https://github.com/bvdcode/home-assistant-myq/pull/8),
  [`b9ce271`](https://github.com/bvdcode/home-assistant-myq/commit/b9ce2717438bb32748e67af857b7172b58465df6))


## v0.2.6 (2026-10-09)

### Refactoring

- Centralize garage door motion state
  ([`6425d6a`](https://github.com/bvdcode/myq-home-assistant/commit/6425d6a28d6b3045668ffda3d90cefb3c9d0e9b9))

- Isolate MFA field selection
  ([`f1754c0`](https://github.com/bvdcode/myq-home-assistant/commit/f1754c019abdbf7086c6d79e3f4576a62bfc2b3c))

- Separate browser callback validation
  ([`064a0cd`](https://github.com/bvdcode/myq-home-assistant/commit/064a0cdc7289f7c7ba68893a57080fb6cdbfd5d0))


## v0.2.5 (2026-10-03)

### Features

- Add garage door state sensor for Alarmo
  ([`5b97320`](https://github.com/bvdcode/myq-home-assistant/commit/5b97320a1116b3c378edc065b636c00a295e6d83))


## v0.2.4 (2026-09-27)

### Refactoring

- Share garage door command execution
  ([`57b3091`](https://github.com/bvdcode/myq-home-assistant/commit/57b309155b47e68381e54be2b06e1f4ae31f125f))


## v0.2.3 (2026-09-27)

### Bug Fixes

- Preserve entities when a garage door is missing
  ([`8f8d877`](https://github.com/bvdcode/myq-home-assistant/commit/8f8d8770fd939d2f27ebc60bb99ffee0b3bc3d62))

### Continuous Integration

- Publish a patch release on every main push
  ([`833a562`](https://github.com/bvdcode/myq-home-assistant/commit/833a562de9bc4c18dd43415713f908690f02d4e3))

### Refactoring

- Load embedded App Check profile
  ([`586dd08`](https://github.com/bvdcode/myq-home-assistant/commit/586dd08fb9304aa4cdd603cbaf50a2a1b0cf3ee7))

- Separate domain models from Home Assistant runtime
  ([`c8200e7`](https://github.com/bvdcode/myq-home-assistant/commit/c8200e702ed143d871014429666afec0654fe45a))

- Separate OAuth and sign-in page handling
  ([`902d16a`](https://github.com/bvdcode/myq-home-assistant/commit/902d16af31207813a76b12eef2806e8df3d10769))

- Share credential flow handling
  ([`ffc50e7`](https://github.com/bvdcode/myq-home-assistant/commit/ffc50e7a496f240024e6ec9a9c82092f85541b40))

- Share HTTP test support
  ([`9ad5308`](https://github.com/bvdcode/myq-home-assistant/commit/9ad5308a2b9031117fe5db1fa576516e979c8631))

### Testing

- Cover token refresh failures and recovery
  ([`aee905d`](https://github.com/bvdcode/myq-home-assistant/commit/aee905db3d8ca72fbaaddaf7aac003910d95bc76))


## v0.2.2 (2026-09-13)

### Bug Fixes

- Tolerate MyQ authentication form variations
  ([`1f0f453`](https://github.com/bvdcode/myq-home-assistant/commit/1f0f45373bdc323ca0571a5055ec024e6d67ae99))

### Documentation

- Add Ko-fi support button
  ([`c285715`](https://github.com/bvdcode/myq-home-assistant/commit/c28571514d4e26b9e327b592b423ffc30c0d2ff9))


## v0.2.1 (2026-09-11)

### Bug Fixes

- Explain how to recover browser callback
  ([`388672d`](https://github.com/bvdcode/myq-home-assistant/commit/388672d49be79f50bea47acf93a98747ed1d1409))


## v0.2.0 (2026-09-11)

### Bug Fixes

- Publish HACS release archive
  ([`a9b1d31`](https://github.com/bvdcode/myq-home-assistant/commit/a9b1d311eb52935fb347ea04853c013594903051))

### Chores

- Add Ko-fi funding
  ([`cc128d8`](https://github.com/bvdcode/myq-home-assistant/commit/cc128d8002db999f64e9194583d7658aeec356b3))

### Features

- Add browser authentication fallback
  ([`704717e`](https://github.com/bvdcode/myq-home-assistant/commit/704717ed8844d06584cbc7c24c923930dff2a01b))

- Expose browser sign-in option
  ([`c658c71`](https://github.com/bvdcode/myq-home-assistant/commit/c658c71cc04e5f22178ab8020a5e54f99d8be9bc))


## v0.1.6 (2026-09-09)

### Bug Fixes

- Refresh browser authentication headers
  ([`cce100b`](https://github.com/bvdcode/myq-home-assistant/commit/cce100b1058c670edaa6196ed61f49189a68b370))


## v0.1.5 (2026-08-11)

### Bug Fixes

- Add high-resolution MyQ icon
  ([`f37f18a`](https://github.com/bvdcode/myq-home-assistant/commit/f37f18a18be1ab832399f464be677d9c7b7e9c44))

### Documentation

- Add Home Assistant quick links
  ([`2af18f5`](https://github.com/bvdcode/myq-home-assistant/commit/2af18f59c8e9fa84bc265f39771f011fe0f15786))


## v0.1.4 (2026-08-06)

### Bug Fixes

- Clarify verification code prompt
  ([`a5e8b5d`](https://github.com/bvdcode/myq-home-assistant/commit/a5e8b5d6463ffd7426a536948946f0836966af5e))


## v0.1.3 (2026-08-06)

### Bug Fixes

- Send browser headers on authorization
  ([`89069f3`](https://github.com/bvdcode/myq-home-assistant/commit/89069f31ef5b5a422346062fcc77fd5f4920e6e4))


## v0.1.2 (2026-08-06)

### Bug Fixes

- Improve identity page diagnostics
  ([`14e2b13`](https://github.com/bvdcode/myq-home-assistant/commit/14e2b13c02dbf95b33c479f911d1f2c6fc9ecfb7))


## v0.1.1 (2026-08-06)

### Bug Fixes

- Detach login HTTP session
  ([`f268cb5`](https://github.com/bvdcode/myq-home-assistant/commit/f268cb50092c431b8a3ee4873858ba7d8164fe24))


## v0.1.0 (2026-08-05)

- Added the initial Home Assistant config flow with email and SMS verification.
- Added automatic session renewal and MyQ account discovery.
- Added garage-door controls, state, availability, and diagnostics.
