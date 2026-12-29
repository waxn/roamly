# Journal lock

_Read when: the journal lock (PIN / biometric unlock for Journals), its endpoints, the web overlay, the Android gate or approve-on-phone, or "hide quick notes"._

**What it is.** An opt-in lock in front of a user's journals, on the web and in the Android app. It is per account (`UserProfile.journal_lock_enabled`, migration `0142`). An unlock is per client (a session, or an app's API key), so a browser and the app each unlock on their own. **Covered:** every `api/journals/*` endpoint except the settings cog (`journal_settings_api`), journal photo files in `serve_media`, the Journals page, and the Ask chat's journal tools. **Deliberately not covered** (the user asked for these to keep working): the year-ago chip, Hearth "on this day", nightly AI titles, recap/summary emails, and quick notes (`api/notes/`). Quick notes get their own switch (below).

**Rules (`tracker/journal_lock.py`, no views, never imports `tracker.views`).**
- **Grant, never in the session:** a `JournalUnlockGrant` row (migration `0143`) per client: `client_hash` = sha256 of the session key, or of the API key id when the request was authenticated by its Bearer key alone (`ApiKeyAuthMiddleware` sets `request.api_key_auth_id`; such an app gets a throwaway session per request). It started out in `request.session` and failed both ways: `SESSION_SAVE_EVERY_REQUEST` makes every request write the whole session back, so with 3 workers × 8 threads a request already running when the unlock (or the relock) landed saved its stale copy over it. Don't move it back, and don't put it in the cache (without `REDIS_URL` each worker has its own LocMem). `test_unlock_lives_outside_the_session` guards this.
  - `marker` is `sha256(user id, journal_lock_version, journal_pin_hash)[:24]`, the same idea as `_adventure_pin_marker`. A PIN change, PIN reset, phone removal or turning the lock off bumps `journal_lock_version` (`bump_version` also deletes the account's rows), which relocks every client at once.
  - `is_unlocked(request, touch=True)` lapses after `IDLE_S` (15 min) without a journal request. A request that passes slides `last_seen` forward with a plain UPDATE, at most every 30 s, so it can't resurrect a relocked (deleted) row. `grant()` also deletes the account's lapsed rows.
  - With the lock off, every request counts as unlocked.
- **Gate:** `@journal_unlock_required` (under `@login_required`) answers `423 {"error": "journal_locked"}`.
- **PIN:** one per account, 4–8 digits, stored with `make_password` (blank when only phones unlock).
  - Wrong-PIN lockout: 5 per 15 min per account (`jpinfail:<uid>`). After that only the password (+ 2FA) unlocks, even with the right PIN.
- **Enrolled phones:** `JournalLockDevice` stores only the sha256 of a random token. The app sends the token only after its BiometricPrompt passed.
- **PIN reset link:** `JournalPinResetTokenGenerator` has its own `key_salt`. The PIN hash, lock version and password hash are in its hash value, so a link works once.
- **Backups:** the lock fields, `JournalLockDevice` and `JournalUnlockRequest` are security config or operational data, and `PROFILE_BACKUP_FLAGS` is an allowlist, so none of them travel. That includes `hide_quick_notes`. No `meta.version` bump.

**Endpoints (`tracker/journal_lock_views.py`).** All are `@login_required`. POSTs are `@csrf_exempt` + `_require_api_intent`, because the app calls them.

| Endpoint | What it does |
|---|---|
| `GET api/journals/lock/` | State: enabled, unlocked, has_pin, devices, pin_locked_out, email_available, totp_enabled, idle_minutes, hide_quick_notes. |
| `POST …/setup/ {password, pin?}` | Turns the lock on and/or sets or changes the PIN. Always needs the password. Once the lock is on, the session must also be unlocked. A PIN change bumps the version and then grants this session. |
| `POST …/disable/ {password, totp_code?}` | Uses `_require_password_and_2fa`, which was split out of `_require_destructive_reauth`. Clears the PIN, phones and requests. |
| `POST …/unlock/` | Takes `{pin}`, `{device_token}` or `{password, totp_code?}`. A removed phone gets `need: "enroll"`. |
| `POST …/relock/` | Clears this session's grant. |
| `POST …/devices/enroll/ {label, password?}` | Needs an unlocked session. With the lock off, it needs the password instead and turns the lock on. Returns `device_token` once. At most 20 phones. |
| `POST …/devices/<id>/remove/` | Needs an unlocked session. Refuses to remove the last way in when no PIN is set. Bumps the version. |
| `POST …/request/` | The approve-on-phone flow below. |
| `GET …/request/<id>/` | The browser's poll. |
| `GET …/requests/` | Open requests, for the app. |
| `POST …/request/<id>/approve/ {device_token} or {pin}` | The phone approves. |
| `POST …/request/<id>/deny/` | The phone denies. |
| `POST api/journals/pin-reset/` | Emails a reset link when `email_enabled()` (3 an hour). Otherwise it answers `need: "password"`. |
| `GET/POST journals/pin-reset/<uidb64>/<token>/` | Standalone page (`journal_pin_reset.html`, works signed out) asking for the password + 2FA + a new PIN. |

Each step goes to the user's own activity log (`journal_*` actions in `_OWN_ACTIVITY_ACTIONS`/`_ACTIVITY_LABELS`).

**Approve on phone.**
1. A browser POSTs `request/`. This creates a `JournalUnlockRequest`: two-minute expiry, with the requesting session's key hashed.
2. A daemon thread sends a push: `push_tasks.send_push_to_user(..., data={'type': 'journal_unlock', 'request_id', 'label'})`. It calls `close_old_connections()` when done.
3. The browser polls `request/<id>/` every 2 s. Only the session that asked can read it. An approval grants **that polling session**, once (`consumed_at`).
4. While the app is in front with the lock on, `MainActivity.watchJournalUnlockRequests` polls `requests/` every 2 s (first check as soon as it comes to the front) (`repeatOnLifecycle(STARTED)`), so the dialog comes up in real time with or without push; a request that disappears (approved, denied, expired) closes the dialog unless the phone is mid-confirmation (`JournalApprovals.busy`). **There is no notification, by choice:** the browser's waiting screen says to open the app, and the official APK has no push anyway (no `GOOGLE_SERVICES_JSON_BASE64` secret). A push that does arrive (a self-built APK with Firebase) only fills `pending`, like the poll. 1.58.0–1.58.3 posted a notification on a `roamly_security` channel; `RoamlyApp` now deletes that channel.
5. The browser waits on a phone graphic with a two-minute countdown (`renderPhone`), polling every second. Giving up on it (another way, Not now, closing) POSTs `deny/`, which closes the phone's dialog on its next poll.
6. Approving never goes out without the phone confirming: an enrolled phone (it holds a device token) uses BiometricPrompt, anything else must type the PIN. The server answers an empty `pin` with 400 `need: "pin"` and doesn't count it toward the lockout. (An approval used to send an empty PIN from a phone whose method wasn't `phone`, which read as "That PIN is not right" with no prompt.)

**Ask.** `ai_tasks.journal_access(profile, unlocked)` returns False (not opted in), True, or `JOURNALS_LOCKED`.
- While locked, the journal tools stay offered, so the model still calls them. `search_journals`, `read_journal_entry` and `propose_journal_entry` answer `LOCKED_RESULT` without reading anything.
- `ask_events` yields `{"type": "journal_locked"}` once per turn. `ask.html` then opens the overlay (cancellable) and calls `regenerate()` after an unlock.
- The app's one-shot `/api/ask/` returns `journal_locked: true` (via `run_ask(..., info=)`).
- `ask_views.send_api` reads the session before streaming, because the session belongs to the request and not to the streamed body.

**Web UI.**
- `static/tracker/journal-lock.js` is loaded by `_journal_lock.html` (`lock_page` = `journals`/`ask`/`settings`). It is a synchronous script at the top of `{% block content %}`, so it sees the page's first fetch. It exposes `window.RoamlyJournalLock.open({cancellable}) → Promise<bool>`.
- The overlay offers a PIN pad, "Approve on my phone" (only when phones are enrolled), "Use my password", and "Forgot PIN?" (the emailed link).
- On `journals` it wraps `window.fetch`: the first 423 from `/api/journals/` opens it.
  - A page rendered locked (`journal_locked` from `journals_view`) reloads after the unlock.
  - A page that locked while open (idle) only closes the overlay, so typed text survives.
  - **Locks when you leave the page**, like the app: `pagehide` (closing the tab, a reload, going to another page) sends a `keepalive` relock (not for its own reload after an unlock); a page restored from the back/forward cache prompts again. **Switching tabs or windows does not lock** (through 1.11.4 a tab hidden for 30 s relocked on return; the user found that too eager); the server's 15-minute idle still applies.
- **Settings → Account & Security → Privacy** (`#privacy-card`) has: turn on with a PIN, change the PIN, lock now, turn off (password + 2FA), the enrolled phones with Remove, and "Quick notes on the map".

**Hide quick notes.** `UserProfile.hide_quick_notes` is saved through `api/journals/settings/` (`hide_quick_notes` key, returned in its payload).
- Web: `map_view` passes it, and `#day-notes` gets `data-off` and removes itself.
- App: mirrored into `UserPreferences.hideQuickNotes` on every `JournalLock.refresh()`. `QuickNotesUiState.hiddenByUser` hides the pill and the map button.
- The evening reminder still opens the note sheet.

**Android (`com.roamly.security`).**
- **`JournalLock`** (Hilt singleton) holds `status` (UNKNOWN/OFF/LOCKED/UNLOCKED, mirrored from the server's state for this app's session), `server`, and `relocks`. Each phone picks a method in `UserPreferences`: `journal_unlock_method` (`phone`/`pin`), `journal_device_token` and `journal_device_id`, all in `SIGN_OUT_KEYS`.
- **Relock on app close, not on background.** `lock()` also POSTs `relock/`; unlocks wait for that POST (`relockSent()`), or it could land after the unlock and undo it. The first `refresh()` of an app run POSTs `relock/` first, since a killed app never got to relock and the server would otherwise still hold its unlock. The process often outlives the app (the tracking service keeps it), so `MainActivity` also calls `JournalLock.appClosed()` from `onDestroy` when `isFinishing` (swiped away, backed out of) and from `onCreate` with no saved state (a fresh Activity is the app being opened again; `onDestroy` isn't guaranteed on a swipe). Going to the background no longer locks: through mobile 1.58.3 an `AppReturns` tick (back after 30 s) did. The server's 15-minute idle still applies; in phone mode `JournalLockInterceptor` quietly re-unlocks, in PIN mode the app asks again.
- **Push token:** `PushRegistration.ensure` (from `MainActivity.onResume`, once per run) registers the FCM token. `FamilyPushService.onNewToken` alone wasn't enough: it only fires on a new token and skips registering when nobody is signed in then (a fresh install), so most phones never got pushes. Turning the lock on in Settings asks for the notification permission (Android 13+).
- **`BiometricGate`** uses `BIOMETRIC_STRONG | DEVICE_CREDENTIAL` on Android 11+, and `BIOMETRIC_WEAK | DEVICE_CREDENTIAL` before that (strong + credential isn't supported there). `MainActivity` is a `FragmentActivity` for it (`androidx.biometric` + `fragment-ktx`).
- **`JournalLockInterceptor`** (OkHttp, after auth) handles a 423 on `/api/journals/`:
  - If the app is unlocked in phone mode (`JournalLockSession.silentToken`), it quietly re-unlocks with the device token and retries. This covers the server's 15-minute idle during a long edit.
  - Otherwise it relocks the app.
- **`JournalLockGate`** wraps the Journals slot in `RoamlyNavHost`. While unlocked with the lock on, it sets `FLAG_SECURE`.
- **`JournalUnlockPanel`** is the lock screen. Phone mode prompts at once. A PIN that works on a phone with no method chosen makes it a PIN phone.
- `JournalsViewModel.clearForLock()` drops all entries on each relock. A dirty editor is written to `JournalDrafts` first.
- **Settings → Privacy** (`ui/settings/PrivacySettings.kt`):
  - "Lock journals" asks Phone lock or Roamly PIN.
  - Phone lock with the account lock off asks for the password, then enrolls.
  - Anything that needs an unlocked session opens the unlock panel in a sheet first.
- **Approve on phone:** `FamilyPushService` routes `type == "journal_unlock"` to `JournalApprovals.offer`. The 2 s foreground poll (or a push, if one arrives) fills `JournalApprovals.pending`; nothing is posted to the notification shade. `JournalApprovalHost` (in `MainActivity`) shows "Unlock journals on …?", and approving runs this phone's own method.
- **Ask:** `AskUiState.journalLocked` opens the unlock panel in a sheet, then `retryAfterUnlock()`.

**Tests:** `tracker/tests/test_journal_lock.py`. **New models/fields ⇒ build + migrate. Mobile change ⇒ rebuild APK + tag.**
