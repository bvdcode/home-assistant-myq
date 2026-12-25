# MyQ for Home Assistant

[![CI](https://github.com/bvdcode/home-assistant-myq/actions/workflows/ci.yml/badge.svg)](https://github.com/bvdcode/home-assistant-myq/actions/workflows/ci.yml)
[![HACS](https://github.com/bvdcode/home-assistant-myq/actions/workflows/hacs.yml/badge.svg)](https://github.com/bvdcode/home-assistant-myq/actions/workflows/hacs.yml)
[![Hassfest](https://github.com/bvdcode/home-assistant-myq/actions/workflows/hassfest.yml/badge.svg)](https://github.com/bvdcode/home-assistant-myq/actions/workflows/hassfest.yml)
[![Support on Ko-fi](https://img.shields.io/badge/Support_on_Ko--fi-FF5E5B?logo=ko-fi&logoColor=white)](https://ko-fi.com/bvdcode)

MyQ connects Chamberlain and LiftMaster garage-door openers to Home Assistant
through the MyQ residential cloud service.

> If this integration makes your daily life a little easier, consider
> [supporting the project on Ko-fi](https://ko-fi.com/bvdcode)

The integration provides:

- configuration entirely through the Home Assistant user interface;
- email or SMS verification during sign-in;
- automatic OAuth token refresh while authorization remains valid;
- discovery of garage doors and [gate openers](docs/garage-doors.md#gate-openers);
- current door state and cloud availability;
- open and close controls;
- on/off controls for standalone MyQ light switches and remote lights;
- a door-open binary sensor for Alarmo and other sensor-based automations;
- vacation mode, work-light, fault, cycle-count, and activation diagnostics
  when provided by MyQ;
- [door history](docs/garage-doors.md#door-history) in Home Assistant Activity and a
  [dashboard example](docs/garage-doors.md#dashboard-example);
- snapshots from attached and standalone cameras and experimental live video for TC cameras;
- experimental [Video Keypad doorbell events](docs/cameras.md#video-keypad-doorbell) for automations;
- faster garage door updates with [MyQ push notifications enabled](docs/garage-doors.md#faster-updates-with-myq-notifications);
- cloud polling every 2 minutes, temporarily more frequently after a command.

## Requirements

- Home Assistant 2026.7.4 or newer;
- a MyQ residential account with at least one connected garage-door opener,
  camera, or light control.

The initial release has been tested with a United States MyQ account. Reports
from other regions are welcome.

## Installation

The integration can be installed through HACS as a custom repository.

[![Open your Home Assistant instance and open this repository in HACS.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=bvdcode&repository=home-assistant-myq&category=integration)

1. Open **HACS**.
2. Select **Integrations**.
3. Open the menu and select **Custom repositories**.
4. Add `https://github.com/bvdcode/home-assistant-myq` as an **Integration**
   repository.
5. Install **MyQ** and restart Home Assistant.

## Configuration

[![Open your Home Assistant instance and start setting up MyQ.](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=myq)

1. Open **Settings → Devices & services**.
2. Select **Add integration**.
3. Search for **MyQ**.
4. Choose automatic or browser sign-in.
5. For automatic sign-in, enter the email address and password used by the
   MyQ app, then select email or SMS delivery and enter the six-digit
   verification code.

### Browser sign-in

You can choose **Sign in with a browser** from the start. Home Assistant
also offers it if a Cloudflare challenge interrupts automatic sign-in.

1. Enter your email if prompted, then select **Open MyQ sign-in** in Home Assistant.
2. **Before signing in**, press **F12** in the MyQ tab in Chrome. Open
   **Network**, enable **Preserve log**, and leave DevTools open while you
   sign in and complete verification.
3. In **Console**, look for `Failed to launch`. If the address is missing or
   incomplete, switch to **Network**, filter by `callback`, and select the
   last redirect. Look for **Location** under **Headers → Response Headers**.
4. Copy the entire URL starting with `com.myqops://android?`, including
   everything after the question mark. Paste it into **Callback address** in
   the same Home Assistant sign-in attempt within 10 minutes. Keep this URL
   private because it contains a sign-in code.

If you opened DevTools too late, start a fresh attempt in Home Assistant.
If MyQ signs you in immediately, copy the **Open MyQ sign-in** link, open
**Network** in a blank tab, enable **Preserve log**, then paste the link
into that tab's address bar.

If MyQ shows **Access denied** after you select SMS or email verification, sign
in to your MyQ account directly and set up a backup verification method using
a phone number or email address. Then try signing in again from Home Assistant.

Browser sign-in completes the interactive login step. It does not bypass
restrictions on token exchange or device API access.

The password is used only during sign-in and is not stored. Home Assistant
stores the issued OAuth tokens in the config entry and refreshes them
automatically. If MyQ rejects token refresh or account access, Home Assistant
requests reauthentication.

## Alarmo

In Alarmo's **Sensors** tab, add the **Door open** binary sensor for each garage
door. It stays on while the door is open or moving. See [door states and polling](docs/garage-doors.md)
for how quickly changes appear.

## Light controls

| Device | Home Assistant entity | On/off control |
|---|---|:---:|
| Standalone MyQ wall switch | `light` | Yes |
| Standalone MyQ remote light | `light` | Yes |
| myQ Work Light camera | **Work light** (`light`) | Yes |
| Built-in opener lamp | **Work light** (`binary_sensor`) | No |

Standalone lights use their MyQ names and support on/off only. You can add
an account with just light controls. On/off control has been tested on
Chamberlain wall switches.

After a standalone light command, status polling starts after 1 second and slows to a
5-second interval until MyQ reports the requested state, for up to 60 seconds.
Light entities show the state reported by MyQ.

On openers such as the LiftMaster 87504R-267, the **Work light** binary sensor
shows whether the built-in lamp is on. Some openers also let you adjust
[how long the lamp stays on and whether motion activates it](docs/garage-doors.md#opener-settings).

## Cameras

Attached cameras appear on their opener's device page. Standalone cameras,
including the Video Keypad, get their own device. TC cameras support experimental
live video. Enable [Camera with audio](docs/cameras.md#live-audio) to listen
over HLS or WebRTC. Talking through the camera requires WebRTC. See the
[camera guide](docs/cameras.md) for snapshots, keypad battery use and LAN-only
streaming, or [connect a garage camera to Frigate](docs/frigate.md).

## Development

See [Development setup](CONTRIBUTING.md#development-setup) for installation and test commands.

## Project status

This is a community-maintained project and is not affiliated with, endorsed by,
or associated with The Chamberlain Group LLC. MyQ, Chamberlain, and LiftMaster
are trademarks of their respective owners.
