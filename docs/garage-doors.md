# Garage door states and polling

Use the cover entity to open and close the door. For Alarmo, add the **Door open**
binary sensor in the **Sensors** tab. Its device class is `garage_door`. It is
off when MyQ confirms the door is closed and on for other known positions,
including while the door is moving. Unknown states stay unknown. An offline
or missing door is unavailable.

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

The cover exposes the latest history entry in its attributes when MyQ reports
one. The attributes are `last_actor`, `last_action`, `last_action_at` and
`last_action_source`. The `last_activation_source` sensor also follows the
source from the latest history entry.

When a new entry is discovered, the integration fires a `myq_device_history`
Home Assistant event. Its data includes the door, action, timestamp and actor
fields returned by MyQ. Use the event in an automation when a door movement
needs to trigger an action immediately.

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

Home Assistant shows a **Work light** switch for myQ Work Light cameras.
The **Work light** sensor on a garage door opener shows whether its built-in
lamp is on.
