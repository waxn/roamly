# Changelog

Notable changes to the Roamly server and its Docker image. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow
[Semantic Versioning](https://semver.org/). The Android app has its own notes
in [`mobile/changelog/`](mobile/changelog/). Before moving to a new release
line, read [docs/upgrading.md](docs/upgrading.md).

## [Unreleased]

## [1.13.1] - 2026-12-31

### Changed

- **Setting up a backup server is three clear steps:** Admin panel → Backup
  server shows what you need first, then one step at a time, and moves on by
  itself when a step is done. Status rows and settings that mean nothing before
  a backup server exists are hidden until then.

### Fixed

- **The setup page says why a change to `.env` did nothing:** a
  `docker-compose.yml` from before this feature doesn't pass the settings on to
  Roamly. The page now notices and shows the lines to add.
- **The secret on that page no longer changes every 10 seconds.**

## [1.13.0] - 2026-12-30

### Added

- **Roamly Wrapped is a full story of your year:** an animated travel map
  follows your trips across a globe, with a plane, car, bike or boat drawing
  the line and your photos popping up where they were taken. Around it: a guess
  at your second town, new towns and passport stamps, your busiest month, day
  and hour, the places you went back to, flights, steps, journal, a travel type
  and a picture to save or share.
- **A page with every year:** `/wrapped/` shows this year's and all earlier
  ones, each poster drawn from that year's own trips.
- **Easy to find:** Wrapped is in the menu of every layout. In December and
  January it is marked as new, with a banner on Overview and Stats until you
  have opened it.

### Changed

- **Flights with tracking off count in Wrapped:** they are taken from your
  flight log, so its total can be higher than the one on Stats.
- **Wrapped opens at once after the first time:** an older count is shown while
  a new one runs, and in season the nightly job prepares it.

### Fixed

- **Driving and cycling have their own names in Wrapped** instead of showing
  as "Vehicle" and "Cycle".

## [1.12.0] - 2026-12-29

### Changed

- **Untitled journal days are titled in the background, gently:** once an
  hour the server titles them one at a time, newest first, and stops for an
  hour as soon as the AI provider answers 429 (rate-limited). Opening Journals
  no longer fires bursts of title requests. Titles you wrote and ones the AI
  wrote before are never replaced, and old days get a title only, no note.
- **Journals stay unlocked while you switch tabs:** the web page no longer
  relocks after 30 seconds in a background tab. It locks when you close it,
  reload it or leave it for another page (and after 15 idle minutes, as before).

## [1.11.4] - 2026-12-29

### Fixed

- **AI errors say what the provider said:** a failed Ask, test connection or
  recap now shows the HTTP status and the provider's own message (OpenRouter's
  upstream error included) instead of a fixed line, and a 403 is no longer
  reported as a rejected API key.
- **Ask no longer ends in a blank answer** when OpenRouter reports an error
  partway through a streamed reply; the error is shown instead.
- **Password managers stay out of the AI API key field:** a browser could
  fill your login password over the saved key, and Save then stored it, so
  the provider rejected the key. Re-enter your key once if AI stopped working.

## [1.11.3] - 2026-12-29

### Fixed

- **Approve on my phone looks better and cleans up after itself:** the
  website now waits on a phone graphic with a two-minute countdown (and Send
  again when it runs out) instead of a spinner, and says to open the Roamly
  app, where the request pops up within a couple of seconds (there's no
  notification). Choosing another way cancels
  the request, so it disappears from your phone too.
- **An approval can't go through without your PIN or fingerprint.** A phone
  could send it with an empty PIN and get "That PIN is not right"; that is
  now refused outright and doesn't count as a wrong PIN.

## [1.11.2] - 2026-12-28

### Fixed

- **Diagnostics → Battery no longer says Roamly uses more than the whole
  phone.** Android reports the mobile radio's time in microseconds, which was
  read as milliseconds: the radio showed over 1,000 minutes an hour, and
  Roamly's estimate over 800% of the drain. A timer that claims to run longer
  than the time measured is now ignored.
- **The app version comparison is easier to read.** It says plainly when
  there is nothing to compare with yet, shows screen-off hours against the
  8 hours needed, and shows no figures for a version with only minutes of data.

## [1.11.1] - 2026-12-26

The journal lock, made dependable.

### Fixed

- **Journal unlocks now stick, and locking now holds.** An unlock or a lock
  could be undone a moment later by another request that was already running,
  so Journals sometimes stayed locked after the right PIN, or stayed open
  after locking. In the Android app this was worse after a long time signed
  in. Everyone has to unlock once more after the upgrade.
- **The website locks Journals again when you leave**: after the tab has been
  in the background for 30 seconds, or when you close or leave the page. It
  used to lock only after 15 minutes without use.

## [1.11.0] - 2026-12-24

An optional lock for your journals.

### Added

- **Lock your journals (optional):** turn it on in Settings → Account &
  Security → Privacy. Journals then ask for your journal PIN before they open,
  and lock again after 15 minutes without use. In the Android app (1.58.1 or
  newer) each phone can use its fingerprint, face or screen lock instead of
  the PIN, and lock again when you leave the app. On the website you can also
  unlock by approving the request on your phone, or with your password (plus
  your 2FA code). A forgotten PIN can be reset from an emailed link that also
  asks for your password.
- **Ask asks first:** with the lock on, the assistant can't read a journal
  until you unlock it; Ask shows the unlock and then answers again. The
  "a year ago today" chip, "on this day", AI titles and summary emails keep
  working as before.
- **Hide quick notes on the map:** a switch in Settings → Privacy (and in the
  app) leaves the "what I did today" pill off the map. Your notes are kept.

### Changed

- **Filling in missed GPS points is now a setting, off by default.** Turn on
  "Fill in missed GPS points while driving" in Settings → Road snapping. While
  it is on, each point your phone skips mid-drive is put back along the road
  every hour, and turning it on fills the last 30 days. If your drives were
  already being filled, they are hidden until you turn it on (nothing is
  deleted).

### Fixed

- **Filled-in points no longer start from a standstill** when the point
  before a gap shows no speed, or 0 mph while you were driving. Their speeds
  now follow how fast the track itself was moving.

### Added

- **`manage.py gapfill_diagnose <username>`** lists every gap of 15–90 s in
  the last week (or `--days N`) and says whether it was filled or which check
  stopped it, so you can see why a drive is not being filled in.

## [1.9.1] - 2026-12-24

A tidier Settings page.

### Changed

- **A tidier Settings page:** the pages are now listed in a sidebar beside
  one column of settings (a tab row on phones), and in the default Chronicle
  layout Settings has the same flat look as the rest of the site. Map and
  general preferences show their explanation under each label instead of
  behind a "?" you had to hover.

### Fixed

- **Devices & sessions on the wrong Settings page:** it showed up under Data
  & Tracking instead of Account & Security. The API device list next to it is
  now called "Tracking devices" so the two are easier to tell apart.

## [1.9.0] - 2026-12-24

Window, middle or aisle filled in for your flights.

### Added

- **Seat type guessed from the seat and aircraft:** a flight with a seat
  number and an aircraft type now gets window, middle or aisle filled in when
  you save it, from that aircraft type's usual cabin layout. A seat type you
  picked yourself is never changed. Flights already in your log are filled in
  once when you upgrade. Some aircraft (the 767 among them) and premium
  economy are left blank, since their layouts vary too much to guess.

## [1.8.3] - 2026-12-24

OpenSky tracks for flights you just took, and imported points on the app's map.

### Added

- **Locations API by insertion order:** `/api/locations/?sort_key=id` pages by
  id. The Android app (1.55.2) syncs its map history this way, so points
  imported with older dates (a flight's Flightradar24 KML, a CSV, a restore)
  reach the phone. Older apps keep using the time order.

### Fixed

- **OpenSky tracks for flights you just took:** Find track on a flight that
  landed less than a day ago no longer says OpenSky has no matching aircraft.
  OpenSky publishes each day's flights overnight, so the flight form now says
  the track isn't available yet and will be added by itself once it is.
- **OpenSky tracks for scanned boarding passes:** a flight with only the
  two-letter airline code (what a boarding pass carries) can now be found in
  OpenSky's departure lists, which use the three-letter code.

## [1.8.2] - 2026-12-23

Battery use compared by app version, and test builds for the Android app.
(1.8.1 was tagged but never published as an image.)

### Added

- **Test builds for the Android app:** the app's update check can ask for test
  builds too (`/api/mobile/version/?test=1`), for its new "Get test builds"
  switch. Everyone else is still only offered finished releases.
- **Battery use by app version:** Diagnostics, Battery now compares how fast your
  phone drains on each version of the Android app, at your current tracking
  settings. It uses what the app's "Log battery use" switch already records.

## [1.8.0] - 2026-12-22

Activities: a map-first page, photos, public links and a place in Journals.

### Added

- **Share an activity:** a public link to one recorded activity, from its page.
  Whoever has it sees the name, route, date, figures, charts, photos and
  captions as they are now, without an account; notes, health figures, times
  of day and the rest of your account stay private. It can end by itself after
  1, 7 or 30 days, and you can turn it off at any time.
- **Activities on Journals:** a day's recorded rides, walks and runs show on its
  journal page, also when nothing is written yet, and each entry in the list
  names them. Tap one to open it.
- **Photos on activities:** add photos to a recorded ride, walk or run, caption
  them, and look through them on its page. They are turned upright and stripped
  of their metadata (location included), only you can open them, and they are in
  your backups. Backup format 32.

### Changed

- **New default look:** Sunken stones replaces the contour lines behind the
  pages, with Field Journal colours, squircle corners and the Chronicle layout
  as before. A look saved to your account stays as it is; Contours is still
  under Settings, Appearance, Background.
- **Activity page:** the route now fills the page, with the figures, notes and
  charts floating over it (on a phone, in a sheet you can drag). It has the
  same basemap picker as the main map, looks the same in every layout, and
  shows an activity's notes, which used to be visible only while editing.
- **Editing an activity** on the web now has the app's tools: type buttons, one
  slider with two handles for start and end, one-minute nudges, and a slider
  for each cut section. Exact times can still be typed.
- **"A year ago today" chip:** the first time you load a page on a new day,
  its popover opens by itself for a few seconds, and the chip keeps an orange
  dot until you look at it. In Chronicle's collapsed sidebar the chip is only
  a small clock icon, so the line was easy to miss.

### Fixed

- **Activity route:** zoomed out, the route on an activity's page broke up
  into dots and then vanished. It is now one solid line at every zoom.
- **Recap emails:** when the AI provider can't be reached at the scheduled
  time (a home model server asleep at midnight, say), the recap no longer goes
  out with the generic "Here's a look back" line. It is held and tried again
  each hour, and sent with the generic line only if the provider is still down
  nine hours after the period ended. The Settings test button still sends
  straight away.

## [1.7.1] - 2026-12-21

The Battery tab changes from 1.6.2, on the 1.7 line.

### Added

- Battery tab: Roamly's Wi-Fi time beside mobile radio, readable names for
  the newest sample's phone and settings fields, and no empty "Roamly
  estimate" on phones that do not give Android's per-app power estimate.
- **Battery tab: what Roamly costs.** A modelled Roamly mAh/h (its own GPS,
  CPU, radio, Wi-Fi and awake time times typical currents, split by part) for
  phones like the Pixel that give apps no per-app battery figure, and a
  measured tracking cost: screen-off drain with tracking on against the same
  while paused from the notification, once there is an hour of each. Both
  also appear per settings combination.

### Fixed

- **Diagnostics → Battery:** the By settings table no longer draws its
  columns on top of each other; charging stretches are shaded on every chart,
  so a blank stretch reads as charging; counters the app had not sent yet
  (it leaves zeros out) are counted from zero instead of being dropped, and
  each per-hour count uses only the hours that measured it.

## [1.7.0] - 2026-12-20

### Added

- **Set up a backup server with one command.** Admin panel → Backup server →
  "Set up a backup server" on the main server gives you a single command to
  paste on a fresh VPS. It installs Docker if needed, adds swap, collects
  every setting from the main server with a one-time code (valid 30 minutes,
  usable once, never stored), starts Roamly, copies your data over, and
  installs a timer that keeps the backup on the main server's version.
- **Failover for tunnels made in the Cloudflare dashboard.** The new "tunnel
  connector" method runs a second connector of your main tunnel on the backup
  server during an outage, so nothing in DNS changes and no Cloudflare API
  token is needed. **Test takeover** on the backup checks the token and the
  tunnel's routes beforehand. The DNS switch stays available.
- **Alert emails for the backup server.** Every admin account is emailed when
  the main server becomes unreachable, when the backup takes over or hands the
  site back, and whenever something breaks: sync falling behind, the backup
  going quiet, a stalled failover loop, different versions, a full disk, a
  tunnel route the backup can't reach, clock drift or forged API requests.
  Each problem is sent once, reminded about while it lasts, and followed by a
  "resolved" email. The backup server sends its own, so you hear about an
  outage even with the main server gone. **Send a test alert** checks it.
- **Photos and other media are mirrored to the backup server** every 15
  minutes, with no SSH, cron or rsync. A run that would delete most of the
  copy holds back and emails you instead.

### Changed

- **All data the two servers send each other is now encrypted end to end**
  (AES-256-GCM, keyed from `HA_SYNC_SECRET`), so a tunnel hostname or a
  plain-http address between them exposes none of it, and Tailscale is
  optional. Only which endpoint is called and transfer sizes stay visible.
  Update both servers together: a server on 1.6 can't talk to one on this
  version (as before, the sync already required the same version on both).
- With a backup server, upgrade the **main server first**, then the backup,
  and remove any media `rsync` cron job on the backup: see
  [docs/upgrading.md](docs/upgrading.md#moving-a-backup-server-to-17).
- The Docker image now includes `cloudflared` (used only on a backup server).
- The backup server's containers rotate their logs instead of keeping them
  forever.
- The privacy pages say the backup server holds a copy of photos too.

## [1.6.2] - 2026-12-21

### Added

- Battery tab: Roamly's Wi-Fi time beside mobile radio, readable names for
  the newest sample's phone and settings fields, and no empty "Roamly
  estimate" on phones that do not give Android's per-app power estimate.
- **Battery tab: what Roamly costs.** A modelled Roamly mAh/h (its own GPS,
  CPU, radio, Wi-Fi and awake time times typical currents, split by part) for
  phones like the Pixel that give apps no per-app battery figure, and a
  measured tracking cost: screen-off drain with tracking on against the same
  while paused from the notification, once there is an hour of each. Both
  also appear per settings combination.

### Fixed

- **Diagnostics → Battery:** the By settings table no longer draws its
  columns on top of each other; charging stretches are shaded on every chart,
  so a blank stretch reads as charging; counters the app had not sent yet
  (it leaves zeros out) are counted from zero instead of being dropped, and
  each per-hour count uses only the hours that measured it.

## [1.6.1] - 2026-12-19

### Fixed

- The admin panel's daily history now starts at the oldest logged request,
  event or upload on a new instance, instead of skipping uploads made before
  the first logged request. This also unblocks the 1.5.0 and 1.6.0 releases,
  whose images were never published because this test failed.

## [1.6.0] - 2026-12-19

### Added

- **Battery tab on the Diagnostics page.** Turn on **Settings → GPS → Log
  battery use** in the Android app (off by default) and the web Diagnostics
  page shows how fast the phone drains at each combination of tracking
  settings, with screen on and screen off apart, and what Roamly itself
  used: GPS time, mobile radio, CPU, time it kept the phone awake, data, and
  Android's own power estimate where the phone has one. Charts of level,
  drain, Roamly's usage and current draw mark each settings change; every raw
  sample exports as CSV or JSON. Needs the next Android release.

## [1.5.0] - 2026-12-19

### Added

- **Trip doc.** Every trip blog now has one shared page for the plan,
  bookings, addresses or a packing list. Everyone on the trip can edit it and
  tick its checkboxes, and people you share the blog with can read it. If
  someone else saved while you were typing, you choose: save yours over
  theirs, load theirs, or copy yours. Nothing is lost silently.
- **Trip pages look like a profile.** A cover banner, the travellers' faces,
  the trip name with its subtitle as a bio, where you are now, and the
  counters on top; posts, the doc and the map below.
- **Three layouts to try (beta).** A toggle in the corner of the trip page
  switches between the doc pinned above the map, three columns (doc, posts,
  map), and Posts / Trip doc tabs. Your pick is remembered in this browser.
- **Admin diagnostics.** Five new Admin panel tabs:
  - **Bots**: which crawlers, AI bots, link previewers, monitors and
    scanners visit, when, how often and what they fetch (robots.txt and the
    sitemap are now logged).
  - **Traffic sources**: the sites that send visitors (domain only),
    campaigns and landing pages.
  - **Uploads**: every point upload from the app, tracker, OwnTracks or
    GPSLogger, with points stored, duplicates, rejections, failures and how
    late they arrived, plus each device's last successful upload.
  - **Security**: vulnerability probes, wrong API keys, failed logins and
    rate-limit hits, with a ranked list of suspicious IPs.
  - **Performance**: p50/p95 response times per route, server errors,
    browsers, operating systems and app versions.

### Changed

- The privacy pages describe the referrer domain, campaign tag, app version
  and the new upload log (`LEGAL_VERSION` 2026-12-19). The upload log follows
  the access-log retention setting and is deleted with the account.
- Requests logged before this release show as "unclassified" in the new
  tabs; they are not rewritten.

- Backups now include each trip blog's doc (backup format 31). Older backups
  still restore.

## [1.4.1] - 2026-12-18

### Fixed

- **Button highlights now slide everywhere, not just on tab pills.** Picking a
  map style slides the highlight to it, and map layer buttons and transport
  chips sweep their fill in from where you clicked (or drain it when turned
  off) instead of switching instantly. It works on every page and layout.

## [1.4.0] - 2026-12-17

### Added

- **Micro-interactions across the web app.** Controls now show what they are
  doing: menus and pickers grow out of the button that opened them; the pill-tab
  highlight glides to the tab you pick; content settles in where a loading
  skeleton was instead of popping; checkboxes squash and switch knobs stretch
  as they flip; a working Save-style button turns into a progress bar; Settings
  and Places search boxes widen while in use; a page's main button leans toward
  the mouse; and trip-blog lightbox photos follow your finger and tilt with
  swipe speed. Delete, revoke and other destructive confirms are now **held**
  for a moment rather than clicked (Enter still confirms). Everything respects
  the system's reduced-motion setting.

### Fixed

- A button passed to a request as its busy element no longer has its label
  replaced by the error box when the request fails.

## [1.3.0] - 2026-12-16

### Added

- **Compressed uploads from the Android app.** The server now accepts
  gzip-compressed upload bodies, so the app's batches of points and cell
  readings go up smaller and keep the phone's mobile radio busy for less time.
  Every API response says the server supports it, and the app only compresses
  after seeing that, so older servers keep getting plain uploads.

- **The AI writes your daily note.** With Journals' "AI title" setting on, a
  day where you wrote an entry but left the quick note empty gets a one-line
  note written from the entry ("Fought the printer all morning; lobster rolls
  at the harbour with Mia"). It shows on the map like any note. A note you
  wrote yourself is never touched, a day with only a note keeps just that
  note, and the AI fills the note once, after which it is yours to edit or
  remove. It runs when you leave the entry and overnight for the last three
  days. Older days aren't filled in.

### Changed

- **Sharper AI journal titles.** The AI title now names what set the day
  apart, in your own words ("Ferry to Vinalhaven with Dad"), instead of
  generic filler like "A Productive Day". It reads your entry and your daily
  note as two separate things and writes in the language you wrote in.

## [1.2.0] - 2026-12-12

### Added

- **`GET /api/achievements/app/`** serves the Android app's Achievements
  screen: the badges plus the Explorer, Regulars, Speed & Distance, Extremes,
  Big Days and Seasons & Years figures, without the county and region
  outlines that make the full payload megabytes.
- **`GET /api/achievements/intro/`** gives the Android app simplified outlines
  of the countries, US states and regions you have visited, for its opening
  animation.

## [1.1.0] - 2026-12-11

### Changed

- **Chronicle is the default layout.** Accounts that never picked a layout
  now open in Chronicle with squircle corners. Anyone who chose Classic, Atlas
  or Hearth keeps it, and Classic is one click away in Settings → Appearance.

### Added

- **Missed GPS fixes are filled in along the road, on every map.** When the
  phone misses a fix or a few while driving, Roamly now puts back one point
  for each missed fix, following the road between the real points either
  side (only when both are on a snapped road). Their speeds ramp from one
  real point to the next, so slowing from 40 to 10 mph over a 30 second gap
  gives points at 30 and 20 mph, spaced the way a slowing car moves. They
  show in the track on the map, Journals, Timeline, Adventures and the
  Achievements town map, marked
  "Filled in (estimated)" when tapped, and never count towards distance or
  stats. The last 30 days are refilled on the next hourly pass.
- **Ask plans trips.** It checks the weather for your dates, finds real
  restaurants, sights and places to stay from OpenStreetMap, and draws custom
  maps: pins coloured by kind, grouped by day, and joined along real roads
  with each leg's distance and drive time. When a plan is ready it can save it
  as a planned adventure with its stops, once you approve.
- **Ask can search the web** for current hours, prices and events, if your
  server's admin sets up SearXNG, Brave Search or Tavily (Admin Panel → Web
  search) and you turn it on in Settings → AI Ask. It can only read pages its
  own searches found or links you gave it.
- **The Achievements highlight maps fill in as you zoom.** Your points were
  one coarse grid over the whole selection, so a zoomed-in street showed a
  scatter. Zooming in now loads the visible area on a finer grid, down to a
  few metres.
- **Journals and Timeline maps follow roads.** With road snapping set up and
  the map's snapped view on, the day is drawn along the roads like on the
  main map, instead of as the recorded zigzag.
- **Ask answers better and faster.** The assistant now gets a guide to which
  lookup answers which question, reads "last weekend" and similar dates
  against today, uses your distance unit, batches its lookups, treats a day
  with no data as no data, and leads with the answer. A custom prompt keeps
  this guide.

### Fixed

- **Underlines stay straight.** With rounded corners (squircle is the
  default), tabs, journal date buttons, list rows and similar underlined
  items picked up the control corner radius, so their underline bent up at
  both ends. They are square again, and a test keeps new ones that way.
- **The Journals map settings open full height.** The basemap and view panel
  was capped at the height of the four map buttons (about 145px) and
  scrolled straight away; it now uses the map's height. The map-source "i"
  is a small chip again instead of a full-size button.
- **Filled-in gaps show on the last day of a date range.** The map editor's
  filled-gap lines read a range's end date as midnight, so a single-day view
  showed none and a longer range lost its last day. They now cover the whole
  day, the same as the map's own points.
- **The adventure editor loads again.** Its script ran before MapLibre and
  the shared fetch helpers had loaded, so the story came up empty, the map
  stayed blank and the page claimed unsaved changes. The public adventure
  page's script had the same order and now runs after them too.
- **No stray template note on the admin Flight data tab.** A two-line
  template comment about OpenSky credits rendered as visible text above the
  credit counter.
- **Admin → Web search opens.** The tab was never registered with the admin
  panel's tab switcher, so it showed a blank page and web search for Ask
  could not be set up.
- **The adventure editor can no longer erase a story it failed to load.**
  Saving sends the whole story, so a save or autosave (leaving the title box
  triggers one) after a failed load replaced it with an empty one. Saving
  now refuses until the adventure has loaded and says to reload.
- **A freshly opened adventure says "saved".** The editor's status label
  started at "unsaved changes" before anything was typed.
- **An adventure can't be saved without a name.** Clearing the editor's
  title and clicking away saved a blank name; the server now refuses it and
  the editor shows why.
- **No "Something went wrong" toast on every page when offline support is
  unavailable.** When the browser refused the service worker (private
  windows, blocked storage, some embedded browsers) the refusal went
  unhandled and set off the page-wide error toast on every load, covering
  the mobile tab bar.
- **Adventure plan avatars show the member's initials or photo.** They were
  drawn as empty circles, and each one made a request for a page called
  "[object Object]".
- **The adventure plan page no longer errors when its map loads first.** If
  the map was ready before the adventure's data, drawing the tracks hit a
  missing value and set off the page's error toast.
- **Ask says why a first question failed.** When the AI could not answer the
  first question of a new chat, the error message was wiped the moment it
  appeared and the address kept a chat link that no longer existed. The
  error now stays on screen, your question goes back in the box, and the
  page returns to a fresh chat.
- **Share links point at your Roamly.** Location share links, trip blog
  invites and trip blog share links were built from the `SITE_URL` setting,
  so an install with a placeholder there handed out links to example.com.
  They now use the address you are on, like adventure invites already did.
  Emails still use `SITE_URL`, because they are sent without a browser
  request.
- **The Journals map stays usable with an entry open on a laptop screen.**
  At 1366px the entry column could take three quarters of the space beside
  the list, leaving a 140px strip of map and the "No tracked location"
  message wrapped one word per line. The column now always leaves at least
  320px of map.
- **A collapsed Journals entry no longer flashes open on load.** The column
  was drawn open until the page script ran, then slid shut.
- **Links to a Journals day open its entry.** `/journals/?date=…`
  (Overview's "Start today's page", the notification bell) selected the day
  but left the entry column collapsed if you had collapsed it before. It now
  opens, without changing your saved choice.
- **No more bright white scrollbars on the dark theme.** Tables that scroll
  (Visits, Achievements, Raw data) showed the browser's light scrollbar;
  scrollbars, date pickers and other native controls now follow the light or
  dark theme.
- **Visits' last column clears the scrollbar.** "Time spent" ran right up
  against the table's scrollbar and looked cut off.
- **Visits → Cities labels its point count as Points.** The column headed
  "Visits" counted recorded points, the same figure the Countries and States
  tabs already call Points.
- **Visits shows dates as "Jan 16, 2026".** The cities table used the bare
  1/16/2026 form, unlike the rest of the app.
- **Switching Visits tabs no longer nudges the page sideways.** The page
  scrollbar appeared on the longer tabs only, shifting everything by a few
  pixels.
- **Achievements' "Most complete towns" lists each town once.** Places that
  are both a Census city and a town subdivision with the same outline, such
  as Belfast, Maine, appeared twice with identical figures. Takes effect at
  the next Achievements scan.
- **Achievements tables fit their cards.** Columns were split evenly, so
  long county names pushed the road tables into a sideways scroll, and
  "Personal records by year" hid its Best day column in a third-width card;
  columns now size to their content, the records table spans the row, and a
  place's state always sits on its own line.
- **The admin Users table no longer overlaps itself.** A long email ran over
  the Joined date; columns now size to their content, the email truncates
  (full address on hover) and dates stay on one line.
- **"Admin panel" is written the same way everywhere.** The page heading,
  nav menus and every "Admin panel → …" hint said "Admin Panel" while the
  browser tab said "Admin panel"; the Access log and Push notifications tabs
  now use sentence case like the others.
- **Admin charts label their axis in whole numbers.** The Logins, signups &
  errors chart could read 1.5, 3, 4.5 for counts.
- **Admin panel tabs are linkable.** The open tab is kept in the address
  (`/admin-panel/#users`), so reloading stays on it, and a link to another
  tab from within the page now switches to it.
- **Admin panel card descriptions match Settings.** They were full-size text
  sitting flush against the field below (Basemaps, Retention and others);
  they are now the smaller muted text with the same spacing as in Settings.
- **Health's total tiles fill the row.** With three tiles on a wide window,
  an empty fourth column was left at the end.
- **Switching between Health and Activities no longer moves the page.** The
  two tabs used different page widths, so the title and tabs jumped
  sideways.
- **Short activities show their time in seconds.** A recording under a
  minute read "0m moving" beside a real speed; it now reads e.g. "23s".
- **Activity charts' unit no longer overlaps the top value.** "km/h" and "m"
  were drawn on top of the highest axis label; they now sit on their own
  line above it.
- **Dropdowns filled after the page loads show their value.** Settings →
  Health → Zepp's "API host" stayed blank although a host was saved, because
  the styled dropdown did not notice options added later.
- **Settings → Devices fits its card.** The table scrolled sideways and
  listed most device IDs twice; the ID now sits under the device's name,
  only when the two differ.
- **Checkboxes and radio buttons use the theme's colour.** Native ones
  (Settings, Admin panel) were white with the browser's blue tick.
- **File pickers match the app's buttons.** The health import's "Choose
  file" was the browser's grey system button.
- **Settings confirms preference changes.** Theme, units and the map display
  options save as soon as you pick them, with no sign they had; a short
  "Saved" toast now shows.
- **Timeline's month labels are no longer cut off.** Scrolled part way
  through a month, the strip at the top showed "ep" for September; the label
  now stays at the left edge while its month is visible.
- **"Recap this day" only appears on days it can recap.** It was offered on
  days with no recorded movement, places or journal (a day holding only a
  logged flight), where it could only answer that there was nothing to
  recap.
- **Maps inside scrolling pages no longer trap the scroll wheel.** On an
  activity, Flights, Achievements, Diagnostics and the Admin panel,
  scrolling over a map zoomed it instead of moving the page; zoom there now
  takes Ctrl/⌘ + scroll (two fingers on touch), and a hint says so. Full-
  screen maps are unchanged.
- **Diagnostics' trash buttons are disabled while the trash is empty.**
  "Restore all" and "Empty trash" could be pressed with nothing in the
  trash.
- **Diagnostics' tabs and headings agree.** The tabs read "Quality Review"
  and "Subway Gaps" above headings in sentence case, and the Subway gaps
  intro began mid-sentence in lowercase.
- **Shared-location gate pages say they are Roamly.** The "This link isn't
  active", sign-in and PIN cards showed a bare message; they now carry the
  Roamly mark, and the inactive one has a "Go to Roamly" button.
- **The calendar's Today button lands on today.** It stopped part way, with
  today hidden under the month's heading.
- **The calendar uses one unit per month.** A month measured in km showed
  "1,234 pts" on days with points but no distance; those days now show no
  figure.
- **The map's range says "Custom dates" when you set both days.** It read
  "All time" while the map showed only the chosen dates.
- **Settings' "per-account" tags stay on one line** on narrow screens,
  instead of breaking at the hyphen.
- **Journals' map message is readable on a phone.** The map buttons sat on
  top of "No tracked location for this day".
- **The map's point count reads naturally.** "0 points · 0 device(s)" and
  the abbreviated "pts" now read e.g. "1 point · 2 devices".
- **On a phone, the open map options panel stops above the point count**
  instead of running underneath it.
- **A new place no longer starts with a pin in the wrong spot.** It dropped
  one at the middle of everywhere you have ever been (often the centre of
  the US, zoomed far out); the map now frames where you have been this past
  week and you click to place the pin.
- **Saving a place without a name says why.** Save only moved the cursor to
  the name box; it now shows "Give the place a name." under it.
- **Saving an incomplete flight says what is missing.** The message appeared
  at the top of the form, out of view, so Save seemed to do nothing; it now
  scrolls into view and the cursor goes to the missing date or airport.
- **Buttons that should be hidden stay hidden.** The app's button style
  overrode the hidden state, so for example Add flight showed "Delete" and
  "Remove track" for a flight that did not exist yet.
- **A new API key needs a name.** Leaving the name blank quietly created a
  key called "My Device"; it now asks for one.
- **Delete and remove dialogs name their action on the button.** About
  thirty destructive confirmations offered a red "OK"; they now read
  "Delete", "Remove" or "Revoke" to match the question.
- **Deleting an API key names it.** The dialog asked "Delete this API key?"
  without saying which; it now names the key and warns that whatever uses it
  stops uploading.
- **A new share link no longer offers "Remove the current PIN".** The option
  is meant only when editing a link that has a PIN, but it showed on every
  new link too.
- **A share link's PIN error shows at the PIN box.** A PIN that wasn't 4
  digits was reported in a toast that vanished; the message now sits under
  the field until you fix it.
- **Revoked and expired share links can be removed.** They stayed in
  Settings → Sharing for good; a Remove button now clears them (live links
  still need revoking first).
- **Share link windows are named the same way throughout.** The preselected-
  window list said "24h" and "1d" next to checkboxes reading "24 hours" and
  "3 days".
- **The share form no longer jumps as you pick its protection.** The
  explanation under PIN and sign-in changed length, pushing the rest of the
  form up and down.
- **Search opens with the query in the link.** `/search/?q=…` showed an
  empty search page; it now runs the search, and each search updates the
  address so it can be shared or reloaded.
- **Search results name the place, not your typing.** The Location column
  repeated the query as typed ("belfast") instead of the matched place
  ("Belfast, Maine").
- **Search counts use thousands separators** ("12,345" points, not "12345").
- **Search's "Re-download" is a quiet button.** Once places were downloaded,
  refreshing them was still the page's bright primary button.
- **The adventure card menu no longer offers "Open on the map" twice over.**
  Its two map items now say what they do: "Open adventure" and "Show its
  dates on the main map".
- **The map's day pickers say they are optional.** Under a chosen range like
  "Last 24 hours" both read "select date", as if a date were still needed;
  they now read "From a day (optional)" and "To a day (optional)".
- **A trip blog no longer says "Now in" a place left weeks ago.** With no
  recent position it showed the last town as current; it now reads e.g.
  "Last seen 71 days ago in Waldo".
- **Trip blogs hide empty country and place counts.** Before any location
  was shared for the trip, the header led with "0 Countries".
- **Settings and Admin panel headings use sentence case** like the rest of
  the app ("Road snapping", "Danger zone", "Delete account"), and the hints
  that point to them match.
- **Search's prompts start with a capital** ("Search a city, state or
  place…", "Searching…").
- **"Recalculate" buttons start with a capital** on Stats, Visits and
  Places, matching the buttons around them.
- **The sign-in pages use sentence case.** Log in, sign up, password reset
  and two-factor screens were written all in lowercase ("log in to your
  account", "i am 18 or older"), unlike the rest of the app and the Django
  field labels beside them.
- **The Dark and Dark Terrain basemaps credit OpenStreetMap.** Their
  attribution read only "© CartoDB"; it now matches the other CARTO maps ("©
  OpenStreetMap contributors © CARTO"), as the OpenStreetMap licence
  requires.
- **An adventure's plan page reads like the rest of the app.** Its labels,
  buttons and messages were all lowercase, and its back link said "trips"
  though it leads to Adventures.
- **The map editor's labels and buttons start with a capital** ("Map
  editor", "Connect via roads", "Count as real data"), and the day list says
  "1 stay" rather than "1 stay(s)".
- **The map sidebar and daily-notes bar use sentence case.** Toggles ("Fog
  of war", "Snapped view"), the notes pill ("What did you do today?"), its
  Save/Remove button and status, and the add-place panel were all lowercase,
  unlike the rest of the app and the notes list beside them.
- **Time per travel type no longer counts gaps in the track.** Hours between
  two walks with the phone off (overnight, say) were added to walking, so
  Achievements and Stats showed most of all time on foot. A gap over 15
  minutes now counts nothing, except during a flight. The next stats
  recalculation rebuilds the figures.
- **Achievements explains its Flying distance.** It counts only the GPS
  track recorded in the air, so it was far below the Flights page's total
  with no word why; a note now says so and links to Flights.
- **Achievements' travel-type donut no longer calls its sum a total.** It
  counts only classified travel, measured per stretch, so it never matched
  the Odometer beside it; the centre now reads "Travel by type" (and
  "Travelling" for time).
- **Achievements' first-visit dates are the earliest across all your
  devices.** The scan reads one device at a time and kept whichever came
  first, so a newer phone could set a country's, state's or town's first
  visit a year late (the US showed Jun 2026 while Visits said Aug 2025). The
  next Achievements scan corrects them.
- **The map's Hide outliers and Snapped view badges match the other
  toggles.** Hide outliers counted "hidden" points even while switched off
  and went blank when switched on with none in view; Snapped view said a
  bare "on". Both now say what they're doing, or "none here".
- **Hiding a tile while editing the Overview no longer jumps the page.**
  Focus moved to the Hidden tray below the grid and scrolled the page down
  to it; it now moves without scrolling.
- **A bad `hours` value no longer crashes the map, stats and distance
  APIs.** `?hours=abc`, a negative number or a huge one returned a server
  error from about ten endpoints; they now fall back to the default window
  or clamp to 50 years.
- **The flight form's Airline field shows an example like its neighbours.**
- **Bad `limit`, `offset`, `page` and `per_page` values no longer crash the
  locations, export, trip timeline and admin log APIs.** A non-number
  returned a server error; it now falls back to the default.
- **Ask's mode chips drop their emoji.** Four of the five carried one
  ("Auto" didn't), unlike every other control in the app.
- **Raw data's empty table reads like the rest of the app.** "no points
  found" was lowercase under a pin emoji; it is now sentence case without
  the emoji.
- **`/api/health/workouts/?limit=-1` no longer returns a server error;** the
  limit is clamped to 1–1000.
- **An unreadable date range no longer turns into an all-history query.**
  Thirteen map, stats, distance, diagnostics, visits, transport, health and
  cell endpoints ignored a `start_date`/`end_date` they couldn't parse and
  scanned your whole history (transport took over 8 seconds); they now use
  their normal default window.
- **A JSON array or string sent to the API gets a clear error instead of a
  server error.** About seventy endpoints assumed the body was an object and
  crashed on `[]`; those whose fallback would act on defaults (start a re-
  geocode, rewrite Zepp settings) now refuse it outright.
- **Form fields without a visible label now have an accessible name**
  (search, API key and device names, diagnostics dates, the Ask box, new
  place name, admin log filters and basemap rows, the trip blog sign-up), so
  screen readers announce what each is for.
- **A map link with a non-numeric or out-of-range `lat`/`lng`/`zoom` falls
  back to your normal view** instead of an empty world map.
- **Health no longer scrolls sideways on a phone.** The step heatmap's
  summary line couldn't wrap and pushed the page to 500px wide; Chronicle
  section headers now wrap on narrow screens.
- **Achievements' by-state table fits a phone screen**: its progress bars
  shrink with their column instead of making the table scroll sideways.
- **Counts read naturally instead of "point(s)".** The editor, settings
  (restore summary, device revoke, import), diagnostics trash and the map's
  line summary now say "1 point" / "3 points" with grouped digits, and agree
  their verbs ("1 point was" / "2 points were").
- **Durations no longer show "60m".** Places' time spent ("20d 15h 60m"),
  Stats, Health, Timeline and the backup/download ETAs rounded the minutes,
  so 59½ minutes printed as "60m" instead of rolling into the hour; they now
  floor the last unit like the shared formatter.
- **Long durations in Wrapped and the summary emails are readable.** A
  year's top town read "3583h 20m"; it now uses the app's shared format
  ("4mo 27d", "1d 2h", "3h 20m").
- **Raw data's "no points" and error messages are fully visible.** They were
  centred across the whole (wider than the screen) table and couldn't wrap,
  so the hint ran off the right edge; they now sit in the visible part of
  the table and wrap.
- **Search's hint and messages are in sentence case** ("No results found",
  "Search failed. Please try again.", the location-denied message and the
  example line).
- **About 150 status, placeholder and confirm messages are in sentence
  case** ("Saving…", "Save failed.", "Loading…", "Delete this entry?", the
  adventure editor, Settings' Zepp/email/backup panels, the Admin downloads
  card, the map's replay and cell badges, share pages). Two checks that
  compared against the old lowercase "saved" text were updated so the
  message still clears.
- **The adventure editor, join page and public adventure page are in
  sentence case**: settings sections ("Sharing", "Access PIN", "Danger
  zone"), the add-block menu, empty states and the invite buttons ("Not
  now", "Create account & join").
- **Loading placeholders and the map sidebar's section labels are in
  sentence case** ("Loading…" on Achievements, an activity and a share link;
  "Waiting for points…"; "Get a key").
- **Places, family places, suggestion dismissals, trip POIs and the editor's
  point move refuse coordinates off the globe** (`NaN`, `Infinity`, latitude
  past ±90): they were stored and broke the radius queries and maps built on
  them.
- **Search “here” and the dwell-points endpoint no longer return a server
  error for a junk number** in the query string (a non-numeric or `nan`
  radius, a `nan` or out-of-range time); the radius falls back to 100 m and
  is held to 10 m–50 km.
- **A Flightradar24 CSV with a huge `Timestamp` no longer fails the flight-
  track upload with a server error**: the column goes through the same
  timestamp parser as the rest of the CSV.
- **Saving or testing the S3 backup settings answers a bad field with a
  message instead of a server error**: a blank-as-null field, a non-numeric
  or negative “Max backups”, and a bucket name, key or prefix past the
  column's length (now cut to fit).
- **Adventure milestones, comments, member invites and new adventures answer
  a null or non-text field with a message instead of a server error**, and a
  milestone title or emoji past its column's length is cut to fit.
- **The themed date picker's empty label reads “Select date”**, not “select
  date”, on every date field that sets no placeholder of its own (Stats
  range, Atlas and Hearth pages).
- **Atlas section headings stay on one line on a phone**: a long side note
  (Health's “daily totals · click a day for detail”) drops below the heading
  instead of squeezing it onto two lines.
- **Classic's phone tab bar no longer overlaps its labels**: with up to 13
  tabs each was 29px wide and the names ran together (“STATSVISITS”); tabs
  now keep their label's width, the bar scrolls sideways, and it opens with
  the current page's tab in view.
- **Classic Places, Journals and Adventures are in sentence case**: buttons
  (“+ New place”), modal titles, section labels, sort options, map hints and
  empty states; “Access PIN”, and “Loading…” with a real ellipsis. Number
  captions keep their small lowercase style.
- **Symbol-led buttons and save states are in sentence case**: “+ Add stop”,
  “+ Add event”, “+ Add place here”, “← Back to map”, “Draw to select”, and
  the Journals save pill (“✓ Saved”, “⚠ Not saved — retry”).
- **An adventure dated at the edge of the calendar (year 1 or 9999) is
  refused, not a server error**: creating one says the date is invalid, and
  an edit with such a date keeps the old one.
- **The map editor ignores a moved or copied point's time in year 1 or
  9999** rather than failing with a server error when it is saved.
- **Chronicle Health's From/To fields open the themed calendar**, like
  Stats, instead of the browser's bare `mm/dd/yyyy` date input.
- **Admin → Logs: a non-numeric, negative or enormous retention period gets
  a message instead of a server error** (0–36,500 days; 0 keeps logs
  forever).
- **Atlas Health's data-source list reads “Automatic (most complete each
  day)”**, as the other layouts do, and an unnamed source shows as “Unknown
  app” on Atlas and Classic.
- **Creating an adventure from the Android app works**: the app sends a
  form, and the server only read JSON, so every adventure created on the
  phone failed with “Invalid JSON”. The server now accepts either. It also
  refuses an adventure whose end is before its start, a name past 200
  characters is cut to fit, and an edited date-only end covers that whole
  day, as it does on create.
- **An adventure created from an Android app already installed** (which
  sends the same instant as both start and end) is stored as ongoing rather
  than ending the moment it began.

## [1.0.3] - 2026-12-09

The 1.0.1 and 1.0.2 tags failed CI on a test-isolation bug and published no
image; this release carries their changes.

### Changed

- **One "Today's journal" tile on the Chronicle Overview.** The editable
  quick note sits above the day's page (mood, title, weather, distance, text
  and photos). Saved layouts that showed the old note tile keep the combined
  tile visible.

### Fixed

- **The Achievements highlight maps look finished.** The map-background
  picker matches the List button beside it in every theme, the zoom buttons
  and the map-source credit follow the theme instead of showing white boxes,
  and both moved to the bottom-left so the list panel no longer covers them.

## [1.0.1] - 2026-12-09

### Fixed

- **AI recaps are short and plain.** Daily recaps are 1-3 sentences and
  period recaps 2-4, with no filler, metaphors or recited durations. The
  daily recap now gets only the stay timeline, journey, distance and
  steps/workouts instead of the period's town and region tallies.
- **Recaps know where home is.** Stays within 250 m of the most-slept-at
  spot over the last 60 days are labelled Home, stays inside a Custom Place
  carry its name, and period recaps may name the home town.
- **A stay that runs from morning into evening** is no longer described as
  a morning outing.
- **Calories stay out of recaps.** Only steps and workouts are passed on.
- **A failed home lookup no longer breaks the request**: it runs in a
  savepoint.

## [1.0.0] - 2026-12-07

### Breaking

- **Docker requires PostgreSQL + PostGIS.** The image no longer falls back to
  SQLite: without a PostGIS `DATABASE_URL` the container exits with
  directions, and `settings.py` refuses the same case inside the image.
  SQLite stays for local development. An install that ran the image on SQLite
  must export its data from the old container **before** pulling (see
  docs/upgrading.md).
- **The image applies migrations itself.** Its entrypoint runs `migrate` and
  `collectstatic` before gunicorn starts, so a compose file needs no
  `command:`. A compose file that still has its own
  `sh -c "migrate && ... && gunicorn"` command keeps working unchanged.
- **The `./tracker/migrations` bind mount is gone** from the example compose
  file and every install guide. Mounting a folder there hides the image's own
  migrations; remove it from your compose file after the checks in
  docs/upgrading.md.
- **The web port binds to 127.0.0.1 by default** in docker-compose.yml.example.
  Set `ROAMLY_BIND=0.0.0.0` to reach the app from other machines.
- **The Supabase option is removed** from `.env.example`: it could not work
  with the shipped compose file. An external PostGIS is an advanced override
  of `DATABASE_URL`.
- **A stale migrations mount now stops the container.** `migrate` fails with
  check `tracker.E001` when the newest migration is missing from
  `tracker/migrations/` on disk, which is what an old
  `./tracker/migrations` volume causes. Remove the mount (docs/upgrading.md).
- **`/media/` is access-checked.** Every uploaded file is served only to people
  allowed to see the rows that name it (journal photos and boarding passes to
  their owner, adventure and trip-blog media to members, PIN-unlocked or
  share-link viewers); anything else is a 404. Android app 1.46 and older
  shows no private photos: update the app to 1.47. Private images hotlinked
  from elsewhere stop loading. Emails and the app's video player get signed
  URLs that expire after 90 days.
- **`?api_key=` in the URL is accepted only on `/api/push/`** (OwnTracks' HTTP
  mode). `/api/push/batch/` and every other endpoint need the
  `Authorization: Bearer` header (or a body field).
- **Adventure PINs are stored hashed.** Migration 0127 hashes every existing
  PIN and cannot be reversed; visitors who had unlocked a page enter the PIN
  again.
- **Backup format 29** carries the hashed PIN. Format 28 and older backups
  still restore (their plain PINs are hashed on the way in).
- **Restores no longer act for other accounts.** Rows are attributed to the
  restoring user, other people's comments come back as guest comments, and
  other people's adventure and circle memberships and alerts are not
  recreated.
- **Imports skip rows without a timestamp** (for example GPX route points and
  KML placemarks without times), which used to be stored at the moment of
  import. They are counted under errors.
- **HA: upgrade the main and backup servers together.** Each signed
  node-to-node request is now accepted only once (1.0 senders add a nonce), and
  the nodes do not sync across versions. Recreate the backup server with its
  override file right after the main server (pull, or `up -d --build` for a
  source build); docs/upgrading.md step 5.

### Added

- `docker/entrypoint.sh` and `docker/gunicorn.conf.py` in the image, with
  `WEB_WORKERS`, `WEB_THREADS` and `ROAMLY_SKIP_MIGRATE`.
- A `HEALTHCHECK` in the image itself.
- `ROAMLY_VERSION`, `ROAMLY_BIND` and `ROAMLY_PORT` in the example compose file.
- This changelog and `docs/upgrading.md`.
- A system check that stops `migrate` on a stale migrations folder.
- Scheduled S3 backups back off after repeated failures (up to a day).
- Keyboard and screen-reader support across the web UI: focus trapping and
  Escape in modals, labelled fields and icon buttons, keyboard-operable rows
  and cards, a visible focus ring; a styled page when a form's CSRF check fails.
- Firmware 1.0.0 for the hardware tracker (L76K GPS module), with a flash-full
  warning on screen and over Bluetooth.

### Changed

- docker-compose.yml.example runs the published image
  (`waxn/roamly:${ROAMLY_VERSION:-1.0}`) instead of building from source; a
  build-from-source override, with the optional DNS settings, is in the
  README. It needs only `SECRET_KEY` and `POSTGRES_PASSWORD` in `.env` and
  derives `DATABASE_URL` from the password.
- The backup-server override sizes gunicorn with `WEB_WORKERS=1` /
  `WEB_THREADS=4`.
- README, the /get/ quick start and the in-app docs download the example
  compose file from an empty folder; README and TESTING.md were rewritten.
- The image's gunicorn now also has `max_requests` 10000 / jitter 500, which
  only the compose command used to pass.
- Background schedulers run in one gunicorn worker only (a PostgreSQL
  advisory lock) and release their database connection before long sleeps.
- One backup export runs per account at a time; leftover archives are swept.
  An export whose worker died is reported as failed after five minutes.
- The adventure settings show "PIN set" instead of the PIN.
- Web copy: sentence case, "Log in"/"Log out", one " — " title separator,
  distances in miles where the unit setting was ignored, text on the primary
  colour at 4.5:1 contrast in every palette.
- django-cors-headers is no longer a dependency.

### Fixed

- The container health check no longer reports a healthy server as unhealthy
  when `ALLOWED_HOSTS` names a real domain (400) or `SSL_REDIRECT` is on (301).
- Spaces in `ALLOWED_HOSTS` / `CSRF_TRUSTED_ORIGINS` (`a.com, b.com`) no longer
  make the second name fail.
- The `SITE_URL` fallback uses port 8001, the port the compose file publishes.
- Restores: one bad row no longer rolls back the restore; media is written
  all-or-nothing; activity versions restore; data-only and `.json` restores
  keep photo rows (captions, order, Story photos) when the files are already
  on the server.
- Imports validate every row and report the rows really added; a refused chunk
  costs only its bad rows.
- Saving a private adventure's settings no longer removes its PIN.
- Scheduled backups run even when the temp-file sweep fails.
- Recorded activities: saves no longer crop or reject the window, version ids
  stay authoritative, and caches refresh after edits.
- Daily distance, search days and the flagged day are bucketed by local date.
- Trip Lines retry a failed local match instead of caching straight lines; road
  matching guards against invalid input and falls back to the Python matcher.
- Deleting a range of data refreshes the caches and stats.
- Pages that write or show a loader report failed requests instead of showing
  success or a stuck spinner (settings, admin panel, adventures, journals,
  flights, plan, places, achievements, diagnostics, Ask).
- Another user's adventure id answers 404, not 500; JSON bodies of the wrong
  type and non-finite numbers answer 400.
- Server answers the Android app relies on: video URLs it can play in the
  phone's player, failed trip-post video chunks trimmed from the upload.
- Firmware: never formats the point log on a mount failure, detects short
  writes and reads, commits the confirmed part of an upload batch, applies
  network task results on the main loop, non-blocking GPS watchdog, removes
  a saved Wi-Fi network with POST.

### Security

- The example compose file no longer publishes the app on every interface,
  where Docker's own firewall rules bypass ufw.
- Local SQLite files, tooling caches and the firmware sources are kept out of
  the image's build context.
- `/media/` files are access-checked per file (see Breaking); signed media URLs
  expire after 90 days.
- Adventure PINs are hashed, locked out per IP and per adventure across IPs,
  and a PIN change revokes earlier unlocks.
- A restore can no longer attach another account's files or act for another
  account.
- HA node-to-node requests are accepted only once.
- API keys in URLs are limited to `/api/push/`.
- Client IPs are logged from the trusted proxy position; the firmware setup
  page escapes single quotes.

## [0.109.0] - 2026-12-05

Recorded activities can be cropped, expanded, cut and paused, with version
history on the web and the phone; backups carry the edits (format 28).

## [0.108.0] - 2026-12-04

Security and data-safety fixes: escaped names in pages, account files deleted
with the account, S3 endpoints checked, restores that no longer roll back
silently, scheduled backups taken over when stalled, schedulers only in
server processes, unstorable points rejected.

## [0.107.1] - 2026-12-04

Shared CSS and JS served as cacheable static files; date-field fixes on
adventures and stats.

## [0.107.0] - 2026-12-03

Active-passive HA with a backup server, a switch for all background
schedulers, and a nightly all-time map precompute.

## [0.106.1] - 2026-12-03

Custom dropdowns and date pickers follow their disabled state.

## [0.106.0] - 2026-12-02

Roamly Wrapped yearly story, a rebuilt welcome tour, and the Timeline's day
map on journals and adventures.

## [0.105.0] - 2026-12-02

The Trip Lines map matcher runs in Rust, matched trips are cached, and the
snapping provider can be chosen up front.

## [0.104.3] - 2026-12-01

Trip Lines are map-matched onto the roads actually driven.

## [0.104.2] - 2026-12-01

Trip Lines follow every road between fixes, querying the corridor piece by
piece.

## [0.104.1] - 2026-12-01

Release-process fix: the footer version is bumped before tagging.

## [0.104.0] - 2026-12-01

Trip Lines follow matched roads and are drawn like the Timeline map.

## [0.103.0] - 2026-11-30

The landing page leads with a replayable year on an atlas.

## [0.102.0] - 2026-11-30

Chronicle-style landing page; /get/ added to the sitemap.

## [0.101.0] - 2026-11-30

Boat as a transport mode with a downloaded water layer, the /get/ quickstart
page, a new public site, and privacy policies in numbered legal form.

## [0.100.0] - 2026-11-29

Delete points from a flight's recorded track on the web map.

Older releases are listed on the repository's
[tags page](https://github.com/waxn/roamly/tags).
