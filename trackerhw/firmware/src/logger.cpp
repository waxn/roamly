#include "logger.h"
#include "config.h"
#include "settings.h"
#include "gps.h"
#include "power.h"
#include "ble.h"
#include "anchor.h"

static LoggerState ls;
static GpsFix best;
static bool haveBest = false;
static uint8_t goodInWindow = 0;
// Slowest Doppler speed seen this window. Movement is judged on this, not on
// one reading: real movement stays above a threshold for seconds, while a
// stationary receiver's Doppler spikes for single epochs (bench: up to 0.65 m/s).
static float winMinSpd = NAN;
static float winMaxSpd = NAN;   // and the fastest: the anchor needs every reading still
static StillAnchor anchor;
// Window start of the last stored point: the still-interval is measured from
// here, on the same clock the windows are scheduled on (measuring from the
// store itself, ~2.5 s later, made every 60 s point land at 80 s).
static uint32_t lastStoreWindowMs = 0;
static uint32_t lastSeenFixAt = 0;

// Balanced / Low power put the receiver in standby between points and wake it
// gpsWakeLeadMs() before the next window, so it has a hot fix ready.
static uint32_t gpsWakeAtMs = 0;   // 0 = no wake scheduled

LoggerState& loggerState() { return ls; }
const StillAnchor& loggerAnchor() { return anchor; }

const char* motionName(Motion m) { return m == MOTION_FAST ? "fast" : m == MOTION_SLOW ? "moving" : "still"; }

static bool adaptive() { return cfg.intervalS == 0; }

uint32_t loggerIntervalS() {
  if (!adaptive()) return cfg.intervalS;
  return ls.motion == MOTION_FAST ? ADAPT_FAST_S : ls.motion == MOTION_SLOW ? ADAPT_SLOW_S : ADAPT_STILL_S;
}

// Gap until the next window: the interval, except while still in a mode where
// the receiver is on anyway — then peek for movement more often than we store.
static uint32_t nextGapS() {
  // Peeking only makes sense when the receiver is running anyway (Accurate);
  // in the standby modes every peek would cost a full wake-up.
  if (adaptive() && ls.motion == MOTION_STILL && gpsWakeLeadMs() == 0) return ADAPT_PEEK_S;
  return loggerIntervalS();
}

static Motion classify(const GpsFix& f) {
  float v = isnan(winMinSpd) ? 0 : winMinSpd;
  Motion m = v >= ADAPT_FAST_MPS ? MOTION_FAST : v >= ADAPT_STILL_MPS ? MOTION_SLOW : MOTION_STILL;
  if (m == MOTION_STILL && ls.haveLast) {
    float d = anchorDistM(ls.last.latE7 / 1e7, ls.last.lonE7 / 1e7, f.lat, f.lon);
    float acc = isnan(f.accM) ? 0 : f.accM;
    if (d > max(ADAPT_MOVE_M, 2 * acc)) m = MOTION_SLOW;
  }
  return m;
}

// Speed up at once (a start must not be missed); slow down only after two
// slower readings in a row, so a red light doesn't drop to one point a minute.
static void updateMotion(Motion m) {
  if (m >= ls.motion) { ls.motion = m; ls.slowerStreak = 0; return; }
  if (++ls.slowerStreak >= 2) { ls.motion = m; ls.slowerStreak = 0; }
}

void loggerReschedule() {
  ls.nextDueMs = millis();
  ls.collecting = false;
}

static bool acceptable(const GpsFix& f) {
  if (!f.valid || f.fixType < 2 || f.sats < 4) return false;
  if (!isnan(f.hdop) && f.hdop > 10.0f) return false;
  if (f.unix < 1577836800UL) return false;   // GPS hasn't decoded a real date yet
  // Waking from standby a receiver can re-emit its last epoch before tracking
  // resumes; bench testing caught one stored as a "new" point one second after
  // the real one. A fix must be newer than the last stored point, and (once
  // the clock is set) current.
  if (ls.haveLast && f.unix <= ls.last.t) return false;
  time_t now = time(nullptr);
  if (gpsInfo().timeValid && llabs((long long)now - (long long)f.unix) > 5) return false;
  return true;
}

static void store(const GpsFix& f) {
  PointRec r{};
  r.seq = nextSeq();
  r.t = f.unix;
  r.latE7 = (int32_t)llround(f.lat * 1e7);
  r.lonE7 = (int32_t)llround(f.lon * 1e7);
  r.altCm = isnan(f.altM) ? INT32_MIN : (int32_t)lroundf(f.altM * 100);
  r.accDm = isnan(f.accM) ? 0xFFFF : (uint16_t)min(65534L, lroundf(f.accM * 10));
  r.spdCms = isnan(f.spdMs) ? 0xFFFF : (uint16_t)min(65534L, lroundf(f.spdMs * 100));
  r.crsCdeg = isnan(f.crsDeg) ? 0xFFFF : (uint16_t)lroundf(fmodf(f.crsDeg, 360.0f) * 100);
  r.sats = f.sats;
  r.hdopX10 = isnan(f.hdop) ? 0xFF : (uint8_t)min(254L, lroundf(f.hdop * 10));
  r.batt = batteryPercentByte();
  r.flags = (f.fixType >= 3 ? 1 : 0);   // bit1 (accuracy from GST) was NEO-6M only
  if (storageAppend(r)) {
    ls.last = r;
    ls.haveLast = true;
    ls.lastAtMs = millis();
    lastStoreWindowMs = ls.windowStartMs;
    ls.recorded++;
    // Remember where we are for the GPS start-up hint. Every 30 min at most:
    // it only needs to be roughly right, and the flash has finite writes.
    if (!cfg.lastPosUnix || r.t - cfg.lastPosUnix >= 1800) {
      cfg.lastLatE7 = r.latE7;
      cfg.lastLonE7 = r.lonE7;
      cfg.lastAltM = r.altCm == INT32_MIN ? 0 : (int16_t)constrain(r.altCm / 100, -500, 9000);
      cfg.lastPosUnix = r.t;
      settingsSave();
    }
  } else {
    ls.writeErrors++;
  }
}

static void finishWindow(bool gotFix) {
  ls.collecting = false;
  ls.lastWindowMs = millis() - ls.windowStartMs;
  uint32_t interval = nextGapS() * 1000;
  // Anchor the schedule to the window start, not its end, so a slow fix
  // doesn't stretch the interval.
  ls.nextDueMs = ls.windowStartMs + interval;
  if ((int32_t)(ls.nextDueMs - millis()) < 500) ls.nextDueMs = millis() + 500;
  uint32_t lead = gpsWakeLeadMs();
  int32_t gap = (int32_t)(ls.nextDueMs - millis());
  // Only stand the receiver down after a good fix: with stale ephemeris it
  // needs to stay on long enough to download a fresh one, or it never fixes.
  if (lead && gotFix && gap > (int32_t)lead + 3000) {
    gpsStandby();
    gpsWakeAtMs = ls.nextDueMs - lead;
    if (!gpsWakeAtMs) gpsWakeAtMs = 1;
  }
}

// Run a finished window's best fix through the stationary anchor: while it
// holds, the point goes down at the anchor with zero speed, so neither the map
// nor the adaptive "40 m away = moving" rule sees the receiver's drift.
static GpsFix anchored(const GpsFix& f) {
  GpsFix r = f;
  if (anchor.update(r.lat, r.lon, winMinSpd, winMaxSpd, r.unix) == ANCHOR_HELD) {
    r.spdMs = 0;
    r.crsDeg = NAN;
  }
  return r;
}

uint32_t loggerNextWakeMs() {
  // When the ESP has to be awake next: to wake the receiver, or shortly before
  // the window itself (to flush stale UART bytes).
  uint32_t t = ls.nextDueMs - 1200;
  if (gpsInfo().asleep && gpsWakeAtMs && (int32_t)(gpsWakeAtMs - t) < 0) t = gpsWakeAtMs;
  return t;
}

void loggerTick() {
  // Paused by the user, or handed off: the phone is near, holds a lease, and
  // the tracker is set to let the phone record while they're together. Or the
  // flash log failed to mount: nowhere to put a point, so the GPS rests too
  // (the screen and Bluetooth status say "Storage error").
  if (!cfg.recording || bleHandoffPaused() || !storageOk()) {
    if (!gpsInfo().asleep) gpsStandby();
    gpsWakeAtMs = 0;
    ls.collecting = false;
    anchor.reset();   // wherever we are on resume, it's not known to be here
    return;
  }
  uint32_t now = millis();
  if (gpsInfo().asleep && gpsWakeAtMs && (int32_t)(now - gpsWakeAtMs) >= 0) {
    gpsWake();
    gpsWakeAtMs = 0;
  }
  if (!ls.collecting) {
    if ((int32_t)(now - ls.nextDueMs) < 0) return;
    ls.collecting = true;
    ls.windowStartMs = now;
    ls.windows++;
    haveBest = false;
    goodInWindow = 0;
    winMinSpd = NAN;
    winMaxSpd = NAN;
    // While still, a window only stores once a full still-interval has passed
    // since the last point; earlier windows just look for movement.
    ls.peekOnly = adaptive() && ls.motion == MOTION_STILL && ls.haveLast &&
                  now - lastStoreWindowMs < ADAPT_STILL_S * 1000 - 1500;
    lastSeenFixAt = gpsLatest().atMs;
    // Normally already woken at gpsWakeAtMs; this covers a resume from pause.
    if (gpsInfo().asleep) { gpsWake(); gpsWakeAtMs = 0; }
  }
  const GpsFix& f = gpsLatest();
  if (f.atMs != lastSeenFixAt) {
    lastSeenFixAt = f.atMs;
    if ((int32_t)(f.atMs - ls.windowStartMs) >= 0 && acceptable(f)) {
      goodInWindow++;
      if (!isnan(f.spdMs) && (isnan(winMinSpd) || f.spdMs < winMinSpd)) winMinSpd = f.spdMs;
      if (!isnan(f.spdMs) && (isnan(winMaxSpd) || f.spdMs > winMaxSpd)) winMaxSpd = f.spdMs;
      if (!haveBest || (!isnan(f.accM) && (isnan(best.accM) || f.accM < best.accM))) {
        best = f;
        haveBest = true;
      }
    }
  }
  bool timeUp = now - ls.windowStartMs >= FIX_WINDOW_MS;
  if (ls.peekOnly) {
    // Two fresh fixes: enough for the minimum-speed test, short enough to keep
    // a peek cheap.
    if (goodInWindow < 2 && !timeUp) return;
    if (haveBest) {
      GpsFix f = anchored(best);
      Motion m = classify(f);
      updateMotion(m);
      if (m != MOTION_STILL) store(f);   // started moving: record it now
      else ls.peeks++;
      ls.consecutiveMisses = 0;
    }
    finishWindow(haveBest);
    return;
  }
  // Stop early on a clearly good fix, or once three fresh fixes have been seen
  // (the best of three is as good as waiting longer usually gets, and every
  // second awake costs battery).
  bool goodEnough = haveBest && ((!isnan(best.accM) && best.accM <= GOOD_ENOUGH_ACC_M) || goodInWindow >= 3);
  // Adaptive judges speed on the window's slowest fix, which needs two.
  if (adaptive() && goodInWindow < 2) goodEnough = false;
  if (goodEnough || timeUp) {
    if (haveBest) {
      GpsFix f = anchored(best);
      if (adaptive()) updateMotion(classify(f));
      if (cfg.minAccM && !isnan(f.accM) && f.accM > cfg.minAccM) {
        ls.filtered++;
      } else {
        store(f);
      }
      ls.consecutiveMisses = 0;
    } else {
      ls.missed++;
      if (ls.consecutiveMisses < 255) ls.consecutiveMisses++;
    }
    finishWindow(haveBest);
  }
}
