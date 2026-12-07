# Tracker ⇄ Roamly protocol

All device calls send `X-Roamly-Client: tracker/<fw>`. Authenticated calls send
`Authorization: Bearer <key>`, where the key is the tracker's **own** `APIKey`
(one per tracker — unpairing revokes exactly that tracker). Server code lives at
the end of `tracker/views.py` (search for "Hardware tracker"); the model is
`HardwareTracker` (migration `0094`).

## Pairing

The code travels from the signed-in browser to the device, through the user's
fingers — a device-authorisation flow run backwards.

1. **Settings → Pair a tracker** → `POST /api/hw/pair/start/` (session +
   CSRF). Returns `{code: "TMBBTMTB", expires_in: 600}`. `T`/`M`/`B` =
   top/middle/bottom button. A new start invalidates the user's previous code.
2. User presses the sequence on the tracker.
3. Tracker → `POST /api/hw/pair/claim/` (public, JSON):
   ```json
   {"code": "TMBBTMTB", "hw_id": "D0CF130AFFCC", "model": "feather-s3-revtft+l76k", "fw": "1.0.0"}
   ```
   → `200 {status:"ok", api_key, device_id:"hw-d0cf130affcc", name, max_batch, server_time, tz, tz_name, utc_offset_s}`
   or `404 {error:"bad_code"}`, `429 {error:"rate_limited"}`.
4. Settings polls `GET /api/hw/pair/status/` → `waiting | paired | expired`.

Codes are single-use (burned on the first matching claim), live 10 minutes, and
are unique across concurrently-pairing accounts (`cache.add`). 3⁸ = 6,561
codes is small, so guessing is bounded by rate limits rather than length: 20
claims per IP per 10 min **and** 60 failed claims per 10 min instance-wide,
which IP rotation can't reset. Re-pairing the same board (same `hw_id`) to the
same account reuses its `Device` (one continuous track) and rotates its key.

## Pre-flight: `GET /api/hw/hello/`

Called before every sync, before anything is read off flash.

* `200 {status:"ok", device_id, name, max_batch, server_time, tz, tz_name, utc_offset_s}` → proceed.
* `401` → the key was revoked (unpaired in Settings). The tracker stops,
  keeps every point, and shows "unpaired!".
* `404` → server predates this API. Nothing is sent.

`tz` is a POSIX TZ string (`EST5EDT,M3.2.0,M11.1.0`) read from the footer of
the zone's TZif file; the zone itself is Roamly's usual per-user zone (from the
newest fix). `utc_offset_s` is a fallback for zones newlib can't parse.

## Upload: `POST /api/hw/upload/`

```json
{
  "batch_id": 123456,
  "status": {"battery": 81.5, "voltage": 3.95, "charging": true, "stored": 2210,
             "quarantined": 0, "free_kb": 870, "uptime_s": 86000, "gps_mode": "balanced",
             "interval_s": 30, "rssi": -61, "boots": 3, "fw": "1.0.0"},
  "points": [
    {"seq": 4865, "t": 1791237597, "lat": 44.4703005, "lon": -69.1195368,
     "alt": 99.6, "acc": 17.0, "spd": 0.39, "crs": 271.5, "sats": 7, "hdop": 1.2, "batt": 81}
  ]
}
```

* `seq` — the tracker's monotonic record id; the only thing the response refers to.
* `t` — unix seconds UTC from GPS time. `lat`/`lon` always 7 decimals (exactly
  what is stored on flash).
* `acc` — estimated horizontal metres: HDOP × 3.5 m (the L76K sends no `GST`;
  the NEO-6M of the first build reported a ~1σ figure from it). `spd` m/s.
  `batt` %. `crs`/`sats`/`hdop` are sent but not yet stored server-side.
* Up to 200 points per request (the tracker sends 100); more → `413`.

Response:

```json
{"status": "ok", "batch_id": 123456, "received": 100,
 "confirmed": [4865, 4866, …], "rejected": [{"seq": 4870, "reason": "bad_time"}]}
```

### Why it can't lose points

* **Confirmation is a read-back.** After `bulk_create(ignore_conflicts=True)`
  the server queries `Location` for this device and these timestamps, and a
  `seq` is confirmed only if a row with that exact timestamp/lat/lon exists.
  `bulk_create`'s return value is useless for this — with `ignore_conflicts`
  it returns every object whether or not it was written.
* **Idempotent.** If the response is lost and the tracker re-sends, the rows
  are already there: `Location.unique_together = (device, lat, lon, timestamp)`
  makes the insert a no-op and the read-back confirms them again.
* **Only an accounted-for prefix leaves flash.** The log is retired strictly in
  order, so the tracker walks the batch until the first `seq` that is in
  neither `confirmed` nor `rejected`, commits everything before it, and sends
  again from there. A batch whose *first* point is unaccounted is retried (×3),
  then the sync stops with everything still on flash.
* **One bad point can't block the queue forever.** If the same point is the
  unaccounted head of the queue in 3 sync runs in a row (runs that got a valid
  reply; a network or server error doesn't count), it is moved to
  `/quarantine.bin` (kept, like a rejected point) and the points behind it flow.
  The count lives in RAM, so a reboot starts it over.
* **The cursor moves only after that check.** `/p/cursor` (segment id + offset)
  is written after the prefix is accounted for; whole segment files are deleted
  only once fully behind the cursor.
* **Rejections are kept.** Only impossible data is rejected (`bad_coords`,
  `bad_time` — before 2020 or more than a day in the future, `missing_field`),
  and those records go to `/quarantine.bin` rather than being deleted.
* **Torn writes are caught.** Every 32-byte record has a CRC-16; after a reboot
  appends go to a fresh segment, so a half-written tail is never extended.

## Server-side cleanup

Tracker uploads get two corrections the firmware deliberately doesn't spend
CPU on:

* **Stationary speed → 0.** Speeds under 2 km/h are zeroed, and so are speeds
  under 5.4 km/h when the position barely moved relative to the neighbouring
  points (< 0.5 m/s implied). A NEO-6M at rest reports 0.3–1.5 km/h of Doppler
  noise; walking moves the fix, so real walking speeds survive.
* **Glitch clusters flagged, not deleted.** A run of 1–6 points that jumps
  ≥ 80 m away and back within 15 minutes while its own Doppler reads
  ≤ 1.5 m/s is marked `suspect` (reason `cluster`). The map's *hide outliers*
  toggle (on by default) hides it and distance totals skip it; the raw fix stays
  in the database. Runs after every upload and in the nightly quality scan.

## Settings endpoints (browser)

`GET /api/hw/trackers/`, `POST /api/hw/trackers/<id>/rename/` `{name}`,
`POST /api/hw/trackers/<id>/unpair/` (deletes the key and the pairing row;
the `Device` and every uploaded point stay), `POST /api/hw/pair/cancel/`.

## Bluetooth

Service `7f6c0001-8a2b-4c3d-9e5f-726f616d6c79`; every characteristic needs an
encrypted, MITM-authenticated bond (passkey shown on the tracker).

| UUID suffix | Props | Content |
|---|---|---|
| `0002` status | read, notify (every 2 s while connected) | JSON: `fw`, `batt{pct,v,state,hours,measured}`, `rec{user,phone_paused,handoff,lease_s,interval,adaptive,motion,recorded,missed}`, `gps{fix,sats,view,gps,bds,glo,hdop,acc,lat,lon,age,snr,asleep,duty,ver,aid}`, `store{ok,low,werr,pending,held,corrupt,free_kb}` (`ok` false = the flash log didn't mount and nothing is recorded; `low` = under 5% free; `werr` = points that failed to write since boot), `sync{msg,running,last_ok,paired,auto}`, `boots`, `crashes`, `last_reset` |
| `0003` settings | read, write, notify | JSON of console keys; write `{"key": value, ...}` (same keys and ranges as `set` on the serial console) |
| `0004` command | write, notify | `{"cmd": "sync"\|"pause"\|"resume"\|"restart"\|"poweroff"\|"forget"}`, or `{"cmd":"lease","ttl":300,"t":<unix>}`; reply `{"ok","cmd","msg"}` |
| `0005` console | write, notify | one console line; output in MTU-sized chunks, `0x04` ends it |

Advertisement: service UUID plus manufacturer data, company `0xFFFF`:
`[version=1, flags, battery % (0xFF unknown), sequence, interval/10 s]`.
Flags: bit0 recording now, bit1 handoff=tracker, bit2 charging, bit3 has a
fix, bit4 paused for the phone's lease, bit5 paused by the user, bit6 pairing
mode. The lease's `t` sets the clock if the GPS hasn't yet.

## Flash record layout (`PointRec`, 32 bytes, little-endian)

| off | type | field |
|---|---|---|
| 0 | u32 | seq |
| 4 | u32 | t (unix s) |
| 8 | i32 | lat × 1e7 |
| 12 | i32 | lon × 1e7 |
| 16 | i32 | altitude cm (INT32_MIN = unknown) |
| 20 | u16 | accuracy dm (0xFFFF = unknown) |
| 22 | u16 | speed cm/s |
| 24 | u16 | course centi-degrees |
| 26 | u8 | satellites used |
| 27 | u8 | HDOP × 10 |
| 28 | u8 | battery % (0xFF = unknown) |
| 29 | u8 | flags: bit0 3D fix, bit1 accuracy from GST (NEO-6M builds only) |
| 30 | u16 | CRC-16/CCITT of bytes 0–29 |
