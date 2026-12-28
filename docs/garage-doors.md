# Garage door states and polling

Use the cover entity to open and close the door. For Alarmo, add the **Door open**
binary sensor in the **Sensors** tab. Its device class is `garage_door`. It is
off when MyQ confirms the door is closed and on for other known positions,
including while the door is moving. Unknown states stay unknown. An offline
or missing door is unavailable.

## Gate openers

When MyQ identifies a LiftMaster opener as a gate, Home Assistant automatically
uses the `gate` device class for its cover. The entity ID stays the same, so
existing automations and dashboards keep working.

## Faster updates with MyQ notifications

1. In the MyQ app, tap the gear icon or your initials and open **Notifications**
   or **Notification and Alerts**.
2. Select your garage door. Edit an existing rule or tap **Add notification**.
3. Set up alerts for both opening and closing. Select **Immediately** and
   enable **Push Notification** for each alert, then save.

The cover and **Door open** sensor update as soon as Home Assistant receives
the event, including when you use a remote or wall button. Repeat the setup for
each garage door. See the [MyQ notification setup guide](https://support.chamberlaingroup.com/s/myq-app/alerts).

Home Assistant shares a device check across the cover and sensors every two
minutes. If push is off or an event is missed, the next successful check updates
the door state. The account list is cached for 15 minutes.

### Choosing an automation trigger

When you use a remote or wall button, the door may finish moving before
Home Assistant sees `opening` or `closing`. A trigger for `open` should
allow both `closed` and `opening` as the previous state.

| Goal | Trigger |
|---|---|
| Turn on the lights when the door opens | Cover changes to `open` |
| Run an action when the door closes | Cover changes to `closed` |
| Detect an open or moving door | **Door open** binary sensor turns on |
| Identify who operated the door | [`myq_device_history` event](#door-history) |

Enable push notifications for both opening and closing to catch short
open-and-close cycles between polls.

### Push diagnostics

If a notification is missed, temporarily enable DEBUG logging for the push
decoder and reproduce the movement:

```yaml
logger:
  logs:
    myqcloud.push_receiver: debug
```

The diagnostic entry contains the notification type and field names without
the account, device serial, notification text or token values. Disable this
logger after collecting the entry.

## After an open or close command

When MyQ accepts an open command for a closed door, the cover immediately shows
**Opening**. Closing an open door works the same way. The cover keeps that
status while MyQ reports the starting position, for up to 60 seconds. Once
MyQ reports a different state, the cover follows subsequent updates, including
a reversal. Sensors always show confirmed MyQ data.

The first status check runs one second after the command. The next checks are
two, three, four and then five seconds apart. Checks continue every five
seconds for at least 30 seconds from the command, even if the door reaches
its target earlier. If the door has yet to reach its target, checks continue
for up to 60 seconds. A new command restarts this schedule for that door.

Regular polling resumes when tracking finishes or the door becomes unavailable.
After failed background updates, retries wait four, eight and then 15 minutes.
MyQ can request a longer delay. A successful update restores the usual interval.
If you disable polling in Home Assistant's system options, the cover updates when
it receives a notification or you request a manual update.

## Door history

Open **Activity** and filter by the garage door or its cover to see entries
such as **Opened by Alex via myQ**. The name comes from MyQ history. MyQ may
list the account owner for a command sent by a Home Assistant automation.
Home Assistant keeps its own record of which automation ran.

When a door opens, closes or stops, the integration requests history for the
affected doors together, once per account. If the action is missing, it checks
again after about 5 and 20 seconds, stopping as soon as the action appears.
Repeated notifications for the same position during those 20 seconds share
the same checks. There is no periodic history poll.

The cover exposes the latest history entry in its attributes when MyQ reports
one. The attributes are `last_actor`, `last_action`, `last_action_at` and
`last_action_source`. Home Assistant restores the last saved action locally
on restart without requesting history or firing the event again. Until new
history arrives, the `last_activation_source` sensor gives priority to the
source currently reported by the opener.

When the integration discovers a new entry, it fires a `myq_device_history`
event. Use `entity_id` or `device_id` to match a registered door. The event
includes `device_name`, `action` and `event_timestamp` (the time reported by
MyQ). The `actor_name` and `actor_source` fields tell you who or what operated
the door when MyQ provides that information.

### Dashboard example

Add a Markdown card to your dashboard and replace `cover.garage_door` with
your cover's entity ID.

```yaml
type: markdown
content: |-
  {% set door = 'cover.garage_door' %}
  {% set action = state_attr(door, 'last_action') %}
  {% set at = state_attr(door, 'last_action_at') %}
  {% set actor = state_attr(door, 'last_actor') %}
  {% if action and at %}
    {% set when = as_timestamp(at) | timestamp_custom('%b %d, %H:%M') %}
    {{ action | capitalize }} {{ when }}{% if actor %} by {{ actor }}{% endif %}
  {% else %}
    No door history available yet.
  {% endif %}
```

The card shows the latest action in local time, for example
**Opened Dec 22, 17:28 by Alex**. If MyQ omits the name, the card shows
just the action and time.

## Opener settings

Supported settings appear under **Configuration** on the opener’s device page.

- **Remote control lockout** enables or disables remote controls. The existing
  **Vacation mode** sensor reports the mode independently.
- **Auto-close timer** sets the delay from 1 to 99 minutes. Set it to 0 to turn
  automatic closing off.
- **Work light duration** accepts 90, 150, 210 or 270 seconds.
- **Motion-activated work light** controls whether motion turns on the light.
  The **Work light** binary sensor shows whether the lamp is currently on.

The integration checks supported settings at startup. It rereads settings every
12 hours and after a change from Home Assistant. Door movement uses a separate
polling schedule.

## Work light control

On myQ Work Light cameras, use **Work light** to turn the lamp on or off.
The **Work light** sensor on a garage door opener shows whether its built-in
lamp is on.
