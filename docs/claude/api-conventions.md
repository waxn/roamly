# URL / API conventions

_Read when: Adventure URLs and editor endpoints._

## URL / API conventions

Adventure API URLs use `/api/trips/` paths (backward compat). View functions are still named `trips_api`, `trip_detail`, etc. — only UI and model classes use "adventure" naming.

Public adventure pages: `/adventure/<slug>/` (`adventure_public.html`); public API: `/api/trip/<slug>/`.

Adventure CMS editor: `/adventures/<id>/edit/` (login + membership required). Endpoints:
- `PATCH /api/trips/<id>/body/` — save body JSON (also accepts `name`, `subtitle`)
- `POST /api/trips/<id>/cover/` — upload cover image
- `POST /api/trips/<id>/cover/delete/` — remove cover image
- `POST /api/trips/<id>/blurbs/<id>/update/` — edit blurb (text, lat/lng, location_name)

Inline pin refs: `[^pin:42]` references a located `AdventureBlurb` (POI) by id. Number computed from document order, not stored. POIs render as coral star markers on editor + public maps; clicking opens a themed popup (author + title + notes + photos). Create/edit via the map "add POI" flow (uses the repurposed `/places/` endpoints).

**Location push contract (`/api/push/`, `/api/push/batch/`).** The uploader may only set a point aside when the server says that point can never be stored: a **400 with a JSON `{"error": …}`** on the single endpoint, or the `rejected` count in the batch's 200. Bad values (unreadable timestamp, non-object entry, impossible coordinates, `device_id` over 100 characters) are rejected; a missing timestamp still means "now", an unreadable one never does. A point the server *failed to write* returns **503**, so the phone keeps the whole batch (duplicates make the retry harmless). Never answer 200 for something that was not stored.

**JSON bodies are type-checked through `tracker/json_body.py`.** `object_body(request)` rejects invalid JSON and anything that is not an object; `text(data, key, max_len)` takes a string (null is `''`) and truncates; `finite_float(value, key, lo, hi)` takes a number or numeric string (null/`''` is `None`) and rejects NaN, ±Infinity, booleans and out-of-range values. Each raises `BadBody`, whose `.response()` is the 400. `update_trip`, `trip_update_blurb`, `trip_create_blurb` (its form coordinates) and `journal_save_api` use them: a list body, `"subtitle": 12` or `"latitude": NaN` was a 500, or a NaN stored in a FloatField. `journal_save_api` checks every field before it creates the day's row, so a rejected body leaves no empty entry. Note `BadBody` subclasses `ValueError`: call a helper outside any `try/except ValueError` that is meant for something else, or it is swallowed.

**Adventure create takes JSON or a form.** `POST /api/trips/create/` reads `request.POST` for a form or multipart body (the Android app's `createTrip` is `@FormUrlEncoded`) and JSON otherwise; `_require_api_intent` still refuses a form that carries no API header. A blank `end_time` means ongoing (stored as 2099-12-31); an end before the start is a 400, on create and on an update that moves a date; a date-only end is the end of that day on both. Coordinates posted to place and editor endpoints go through `_lat_lng` (finite, on the globe), and adventure and editor timestamps outside years 1900–9998 are refused (`_iso_dt`, `_parse_dt`), because moving them to UTC overflowed. When the app's API changes, check its calls against the handlers: every `@FormUrlEncoded`/`@Multipart` call must land on a view that reads `request.POST`/`FILES`, and every `@Body` call on one that parses JSON.
