# Pawport for Home Assistant

Control a [Pawport](https://pawport.com) smart pet door from Home Assistant. Lock it, hold it open, change its settings, and see where your pets are and when they last went through.

> [!WARNING]
> This is early! It uses the same cloud API as the Pawport app, which Pawport doesn't document, and so far it's only been tested on one door. Expect rough edges, and please open an issue with diagnostics if anything looks off.
>
> Not affiliated with or endorsed by Pawport.

## Supported devices

The Pawport Smart Pet Door and Smart Pet Tag.

## What you get

Each door, pet and Smart Pet Tag on the account becomes a device. New ones appear on their own, and ones removed from the account are cleaned up.

### Door

| Entity | Type | Notes |
| --- | --- | --- |
| Door | Lock | Same lock as in the Pawport app |
| Door | Cover | Open holds it open until you close it |
| Battery | Sensor | Percent charge, only with the optional battery fitted |
| Charging | Binary sensor | Only with the optional battery fitted |
| Plugged in | Binary sensor | |
| Problem | Binary sensor | On when the door reports a jam or an alarm |
| Connectivity | Binary sensor | Off while the Pawport cloud can't reach the door |
| Last seen | Sensor | When the door last reported to Pawport, every few minutes and on each door event, off by default |
| Self-check | Binary sensor | On when the door's own health report names a problem: any part not reading "healthy", or a fault flag. The report is in its attributes. Unknown while the door is offline or its report is out of date. Only for doors that send one (firmware 3.x). Problem, above, is the door's jam or alarm signal; this is its wider self-check |
| Last restart | Sensor | When the door last started, worked out from its uptime. Only for doors that report it (firmware 3.x) |
| Inside sensor, Outside sensor | Binary sensor | Whether each of the door's sensors is connected. Its firmware version is an attribute |
| Rain lock active, Lightning lock active | Binary sensor | On while a weather lock is holding the door shut |
| Firmware | Update | Shows when new firmware is out (install it from the Pawport app) |

Settings, with the same choices the Pawport app offers:

| Entity | Type | Range |
| --- | --- | --- |
| Lights | Light | On or off, brightness and color |
| Sound, Rain lock, Lightning lock | Switch | On or off |
| Panel buttons | Switch | Off disables the buttons on the door |
| Volume | Number | 0 to 5 |
| Inside tag range, Outside tag range | Number | 1 to 5, about 1 to 5 feet |
| Time to close | Select | 5, 10, 15 or 30 seconds |
| Open angle | Select | 90° or 120° |

Schedules set up in the Pawport app:

| Entity | Type | Notes |
| --- | --- | --- |
| Schedule *name* | Switch | One per lock schedule, to turn it on or off. Its attributes show the days, the time window, and what it allows (in only, out only, or locked) |
| Light schedule | Switch | Turns a light schedule on or off. A door with several gets one each, named after them |
| Roam schedule *name* | Switch | One per roam schedule (the door held open), to turn it on or off |

### Pet

| Entity | Type | Notes |
| --- | --- | --- |
| Last door event | Sensor | Came in, or opened the door from inside |
| Last trip | Sensor | When the pet last used the door |
| Trips outside today | Sensor | Resets at midnight in your Pawport home's time zone |
| Time outside today | Sensor | |

There's no inside or outside sensor on purpose. A pet opening the door from inside doesn't always go out, and Pawport only knows a trip happened once the pet comes back in.

### Smart Pet Tag

| Entity | Type | Notes |
| --- | --- | --- |
| Battery | Sensor | Keeps its last good reading through a junk one |
| Battery voltage | Sensor | The coin cell's voltage, off by default |
| Connectivity | Binary sensor | |
| Firmware | Update | Shows when new tag firmware is out (install it from the Pawport app) |
| Sleep mode | Binary sensor | Whether Sleep mode is on (turn it on or off in the Pawport app) |
| Last rest | Sensor | When Sleep mode last paused the tag while the pet rested near the door. Only for tags with Sleep mode |
| Rests today | Sensor | How many times that happened today. Tags report rests through the door, so they show up while the tag is near it |

## Installation

### HACS

1. In HACS, search for **Pawport**.
2. Download it and restart Home Assistant.

### Manual

Copy `custom_components/pawport` from the [latest release](https://github.com/com6056/ha-pawport/releases/latest) into your `config/custom_components/` directory and restart Home Assistant.

## Setup

**Settings > Devices & services > Add integration > Pawport**, then enter your Pawport account's email. Pawport emails you a sign-in code, and that's it. The session doesn't expire, so you shouldn't need to sign in again unless Pawport ends it.

If your account also has a password, you can use that instead of the code. It's saved so the integration can sign back in on its own. The Pawport app doesn't offer a way to set one, though, so most accounts sign in with the code.

Google and Apple sign-in won't work here, since their sign-in tokens only go to Pawport's own app. If your account uses one of them, the emailed code is still the way in.

To follow a change to the account's email, or to switch to a password, use **Reconfigure** from the integration's menu.

## Use cases

- Keep pets in when something makes the yard unsafe, like a gate left open, the pool cover off, or a delivery at the side door.
- Get a notification when a pet comes back in, or when one opens the door after dark.
- Lock up when everyone leaves, or switch to a stricter lock schedule while you're away.
- Track how long each pet spends outside, with Home Assistant's history and statistics.

## Examples

Lock the door while the backyard gate is open, and unlock it once the gate has been closed for a minute:

```yaml
automation:
  - alias: Pet door follows the backyard gate
    triggers:
      - trigger: state
        entity_id: binary_sensor.backyard_gate
        to: "on"
        id: opened
      - trigger: state
        entity_id: binary_sensor.backyard_gate
        to: "off"
        for: "00:01:00"
        id: closed
    actions:
      - action: "lock.{{ 'lock' if trigger.id == 'opened' else 'unlock' }}"
        target:
          entity_id: lock.dog_door
```

Tell me when a pet comes back in:

```yaml
automation:
  - alias: Pet came in
    triggers:
      - trigger: state
        entity_id: sensor.biscuit_last_door_event
        to: came_in
    actions:
      - action: notify.mobile_app_my_phone
        data:
          message: "Biscuit came in."
```

Remind me if the door has been locked for an hour:

```yaml
automation:
  - alias: Pet door still locked
    triggers:
      - trigger: state
        entity_id: lock.dog_door
        to: locked
        for: "01:00:00"
    actions:
      - action: notify.mobile_app_my_phone
        data:
          message: The pet door has been locked for an hour.
```

## How it updates

The integration polls the Pawport cloud every 30 seconds and right after every command. The cloud can take a second or two to report a change, so until it does the lock reads locking or unlocking, the door opening or closing, and a setting (lights included) shows its new value, with a few quick door-only checks in the next 10 seconds. If the change never shows within 15 seconds, the cloud's reading comes back.

The door's self-check is read every 5 minutes, the tags' rests every 15 and tag firmware hourly, each in its own query beside the main poll. If one fails, only its entities go unavailable, and only after three failures in a row. If Pawport renames or removes a field, the integration reads everything else without it and raises a repair in Home Assistant naming the field. If the field is part of the main 30-second read, it also removes no devices or entities on its own until Home Assistant restarts or the integration is reloaded. Some fields can't be left out safely: IDs, the doors themselves, a list whose IDs appear nowhere else in the read (tags, schedules), and names shared by several parts of the read (such as `name`, `firmwareVersion` or a schedule's times). Losing one of those still stops updates until the integration is updated, as before. There's no local API, so it needs internet access.

## Known limitations

- Schedules can be turned on and off, but creating or editing them, and per-pet door access, stay in the Pawport app.
- Sleep mode is turned on and off in the Pawport app, which asks you to bring the tag to the door.
- Firmware updates are shown but not installed from Home Assistant.
- State can lag the door by up to 30 seconds when it changes outside Home Assistant.

## Troubleshooting

- **Download diagnostics** from the integration's menu. Tokens and your email are stripped out automatically.
- To enable debug logging:

  ```yaml
  logger:
    logs:
      custom_components.pawport: debug
  ```

## Removal

**Settings > Devices & services > Pawport > three dots > Delete**, then remove it from HACS if you installed it that way.

## Development

Needs [uv](https://docs.astral.sh/uv/).

```bash
scripts/setup     # install the dev environment
scripts/lint      # format, lint, type check
scripts/test      # tests with coverage
scripts/develop   # run Home Assistant at http://localhost:8123 with this integration
```

Release by pushing an annotated tag whose message is the release notes, like `git tag -a v1.2.3 -F notes.md --cleanup=verbatim && git push origin v1.2.3` (a `-beta.N` suffix makes it a pre-release). A workflow creates the release with `pawport.zip` attached and the version set from the tag. The zip can't be changed once a release is out.

## License

[MIT](LICENSE)
