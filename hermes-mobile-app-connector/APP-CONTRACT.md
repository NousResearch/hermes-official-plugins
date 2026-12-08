# App-side contract for the new capabilities

This is what the Hermes mobile app has to implement for device status, shared
notifications and watched places to work end to end. The plugin side is
complete and tested; nothing here exists in the app today. The wire format is
in `openapi.yaml`; this file covers what OpenAPI cannot say.

Nothing changes for an app that implements none of it. Each capability is
independent: an app can ship one and not the others.

## 1. Discovering what the host understands

`GET /setup` now returns `capabilities: {grants, features, events}`.

- Absent: the host runs an older plugin. Offer none of the new grants. An older
  plugin answers `409 Unknown permission` to a registration that names one, and
  that refuses the whole registration, old grants included.
- Present: offer only grants listed there.

## 2. Registration (`PUT /devices/{device_id}`)

New optional fields:

| Field | Meaning |
|---|---|
| `platform` | `ios` or `android`. Shown to the agent in `mobile_devices`. |
| `app_version` | Version and build, at most 32 printable characters, such as `1.0.0 (49)`. |
| `features` | Add `device.status`, `notifications.recent`, `geofences` for each one this build implements. |
| `scope.notification_apps` | `[{id, title}]`, at most 64: the apps the user picked. Empty drops `notifications.read`. |
| `geofence_ids` | The ids of the places the phone is watching right now for this profile. Send it on every registration once the app implements geofences. A place the phone confirmed in the last five minutes is never dropped by it, so a list composed just before a confirmation is harmless. |

New grants: `device.read`, `notifications.read`, `location.geofence`.
`location.geofence` is separate from `location.read` on purpose: the settings
screen should present it as its own switch, with the system's background
location prompt behind it.

## 3. Operations the phone is sent

Claimed through `POST /devices/{device_id}/pending` and answered through
`POST /devices/{device_id}/results/{request_id}` exactly like existing ones.
`result.data` shapes below are what the tool descriptions promise the agent.

### `device.status` (no arguments)

```json
{"battery_level": 0.62, "charging": false, "low_power_mode": false,
 "network": "wifi", "time_zone": "Europe/London", "locale": "en-GB",
 "os": "android", "os_version": "17", "app_version": "1.0.0 (49)", "model": "Pixel 10"}
```

`network` is `wifi`, `cellular` or `offline`. Omit what the system will not say.

### `notifications.recent`

Arguments: `since` (ISO 8601, default last 24 hours), `apps` (subset of the
shared ids, default all shared), `query` (case-insensitive, title or text),
`limit` (1 to 50, default 20).

```json
{"notifications": [
  {"app": "com.example.mail", "app_title": "Mail", "title": "Ada Lovelace",
   "text": "Lunch on Friday?", "posted_at": "2027-01-15T08:00:00+00:00"}
]}
```

- Return only notifications from apps in the device's current selection, even if
  `apps` names one. The host checks this too, but the phone's selection is the
  authority.
- Recommended: leave out notifications the system marks sensitive, and redact
  one-time codes by default. The agent is told not to repeat codes, but text it
  never receives cannot leak.
- iOS has no API for this. An iOS build never registers the feature or offers
  the grant.

### `geofences.set`

Arguments as claimed: `label`, `note`, `latitude`, `longitude`, `radius_m`,
`on` (`enter` or `exit`), `repeat`, `expires_at`. The host fills in every
default before the phone claims the request (200 m, `enter`, once, 30 days), so
the phone never has to guess one.

- **The place's id is the request's `id`.** Register the region under that id.
- Answer `succeeded` only once the system has accepted the region. The host
  treats the place as watched from that answer and not before.
- Answer `unavailable` when background location is not granted, `failed` when
  the system refuses the region (for instance at its own limit).
- If the answer is refused with `409` (the request expired, or the agent
  removed the place while the phone was working), remove the region again.
- The system may report a crossing before the confirmation has landed, when the
  user is already there. The host answers that event `ignored`,
  `not_confirmed`, `remove: false`: keep the region, and send the same event
  once more (same `event_id`) after the confirmation has been answered `200`.
- Keep, per region, the host and profile it belongs to (events need
  `?profile=`), and enough to register it again after a reboot where the system
  does not keep regions itself (Android): the host has no route that returns
  coordinates.
- A phone watches at most 20 places per profile on the host's count. If the
  system's own limit is reached first (iOS allows 20 regions per app across
  every host and profile), answer `failed`.
- Apply `expires_at` on the phone as well when the system supports it. The host
  ends the place then regardless.
- `note` is not needed on the phone and should not be shown as an instruction.
  It is included because it is part of the request record.

### `geofences.remove`

Arguments: `id`. Stop monitoring that region and answer `succeeded`, also when
the phone no longer has it. The host has already stopped counting it.

## 4. Keeping in step: `geofence_ids` in the `/pending` answer

For an app that registered `geofences`, every `POST /devices/{device_id}/pending`
answer carries `geofence_ids`: every place the phone should be watching for
that profile, including one in `requests` it has yet to confirm. Stop
monitoring any region for that profile whose id is not in the list. This is how
the phone hears that the agent removed a place, that one ended, or that the
user's grant was withdrawn from another client.

If the list names a place the phone does not hold (the user removed it on the
phone within five minutes of confirming it, so the host kept it), register
again with the current `geofence_ids`.

A new pairing token for an existing device id starts with no places and no
queued requests: after a reinstall the phone should clear its regions for that
host.

## 5. The one request the phone starts: `POST /devices/{device_id}/events`

Send it when the system reports a region crossing, with the pairing token
header, from the background.

```json
{"type": "geofence", "geofence_id": "<request id>", "transition": "enter",
 "occurred_at": "2027-01-15T08:00:00+00:00", "event_id": "<stable per crossing>"}
```

- `event_id`: 8 to 64 characters, generated once per crossing and reused for
  every retry of it. That makes a retry a no-op. The host remembers it for 24
  hours.
- Send no other fields: the route refuses a body with any (`422`).
- `occurred_at` is the system's time of the crossing. Up to five minutes of
  clock difference either way is tolerated, and up to six hours of delay.
- Retry on network failure and on `503`. Do not retry on `409` or `422`.
- On `403` the pairing is gone: stop monitoring every region for that host.

The answer:

| `status` | `remove` | What the phone does |
|---|---|---|
| `accepted` | `true` | The place fired and is finished: stop monitoring it. |
| `accepted` | `false` | A repeating place: keep monitoring. |
| `ignored` | `true` | The host no longer has this place (removed, ended, grant withdrawn): stop monitoring it. |
| `ignored` | `false` | Not counted this time (`not_confirmed`, `other_transition`, `cooldown`, `rate_limited`, `stale`, `clock`, `unavailable`): keep monitoring, do not retry this crossing (`not_confirmed` excepted, see `geofences.set`). For a place that fires once, the next crossing counts. |

The phone never sends the label, note or any other text in an event, and the
host would not use it if it did.

## 6. What the user should be able to see and do on the phone

These are product requirements the plugin cannot enforce:

- A list of watched places per agent, with their labels and notes, and a way to
  remove each one. Showing the label and note for the user to confirm before
  answering `succeeded` to `geofences.set` is the strongest protection against
  an agent that was misled into setting one, and is recommended. After a removal, the next registration's `geofence_ids` tells the
  host.
- The per-app notification selection, defaulting to none.
- Turning any of the three switches off should register at once, since the
  host cancels queued work and stops places the moment it hears.
