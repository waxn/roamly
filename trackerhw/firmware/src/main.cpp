// Roamly hardware tracker — main loop.
//
// The loop is cooperative: GPS bytes, buttons, the gauge, the console and the
// setup hotspot are all polled here, the logger collects a point each interval,
// and between points — screen off, on battery, nothing pending — the ESP32
// light-sleeps until shortly before the next window. Uploads run in their own
// task (net.cpp) so a slow server never delays a point.
#include <Arduino.h>
#include "config.h"
#include "settings.h"
#include "storage.h"
#include "gps.h"
#include "power.h"
#include "logger.h"
#include "net.h"
#include "ui.h"
#include "util.h"
#include "console.h"
#include "ble.h"

void applyTimezone() {
  char tz[64];
  if (cfg.tzAuto && cfg.tzPosix[0]) {
    setenv("TZ", cfg.tzPosix, 1);
    tzset();
    // The server also sends the zone's current offset. If newlib couldn't make
    // sense of the POSIX string (exotic <+05>-5 style names), the computed
    // offset won't match, and a fixed offset is better than UTC.
    time_t now = time(nullptr);
    if (now > 1600000000 && labs(localOffsetS(now) - cfg.tzOffsetS) <= 60) return;
  }
  long m = cfg.tzAuto ? cfg.tzOffsetS / 60 : cfg.tzManualMin;
  // POSIX offsets are west-positive: UTC+2 is "LOC-2:00".
  snprintf(tz, sizeof tz, "LOC%s%ld:%02ld", m > 0 ? "-" : "", labs(m) / 60, labs(m) % 60);
  setenv("TZ", tz, 1);
  tzset();
}

void appSettingChanged(int id) {
  switch (id) {
    case S_INTERVAL:
    case S_GPSMODE:
      gpsWake();
      gpsApplyMode(cfg.gpsMode, cfg.intervalS);
      loggerReschedule();
      break;
    case S_RECORDING:
      if (cfg.recording) { gpsWake(); loggerReschedule(); }
      break;
    case S_FLIP:
    case S_BRIGHT:
      uiApplyDisplaySettings();
      break;
    case S_TZ:
      applyTimezone();
      break;
    case S_BATT:
      powerPoll(true);
      break;
  }
}

void appPowerOff() {
  uiBootMessage("Powering off", "hold middle 3 s to turn on");
  delay(1200);
  gpsStandby();   // held low through deep sleep by powerDeepSleep(); gpsBegin() wakes it
  delay(100);
  powerDeepSleep();
}

static void syncScheduler() {
  static bool wasExt = false;
  static uint32_t extSince = 0;
  const PowerInfo& p = powerInfo();
  SyncStatus& ss = syncStatus();
  bool ext = p.external;
  if (ext && !wasExt) extSince = millis();
  wasExt = ext;
  if (!cfg.autoSync || !ext || !isPaired() || ss.running || netPortalActive()) return;
  if (millis() - extSince < 15000) return;   // let the charge state settle first
  uint32_t wait;
  if (!ss.lastAttemptMs || (int32_t)(ss.lastAttemptMs - extSince) < 0) wait = 0;   // new charging session
  else if (ss.unpaired) wait = 3600000;
  else if (ss.lastOk) wait = SYNC_REPEAT_MS;
  else wait = SYNC_RETRY_MS[min<int>(ss.fails ? ss.fails - 1 : 0, 2)];
  if (ss.lastAttemptMs && millis() - ss.lastAttemptMs < wait) return;
  netStartSync(false);
}

static void maybeSleep() {
  const PowerInfo& p = powerInfo();
  if (uiScreenOn() || uiWantsAwake() || syncStatus().running || pairState() == PAIR_RUNNING) return;
  // On USB/charger there's no battery to save, and a USB host would lose the
  // console across every sleep.
  if (p.usbHost || p.external) return;
  if (bleActive()) return;   // radio on: advertising window or a connected phone
  const LoggerState& ls = loggerState();
  if (ls.collecting) return;
  int32_t ms = (int32_t)(loggerNextWakeMs() - millis());
  if (!cfg.recording || bleHandoffPaused()) ms = 60000;
  // Wake for the next Bluetooth window too, or the phone stops seeing us.
  uint32_t bw = bleNextWakeMs();
  if (bw) ms = min(ms, (int32_t)(bw - millis()));
  if (ms < 400) return;
  Serial.flush();
  if (powerLightSleep((uint32_t)ms) == WAKE_BUTTON) uiWakeFromButton();
  powerPoll(true);
}

static void gpsWatchdog() {
  // A module that goes silent while it should be talking (loose wire,
  // brown-out) gets its saved UART re-opened rather than leaving the logger
  // waiting forever. Never the full pin scan (over a minute of probing, which
  // stalled everything here when it ran inline): that is the console's
  // "gps detect". Each failed attempt doubles the wait, up to 30 min.
  static uint32_t lastCheck = 0, nextTryMs = 0, backoffMs = 0;
  static bool wasProbing = false;
  uint32_t now = millis();
  GpsInfo& g = gpsInfo();
  if (wasProbing && !gpsProbing()) {   // an attempt just ended
    if (g.detected) backoffMs = 0;
    else backoffMs = backoffMs ? min<uint32_t>(backoffMs * 2, 30UL * 60 * 1000) : 60000;
    nextTryMs = now + backoffMs;
  }
  wasProbing = gpsProbing();
  if (now - lastCheck < 30000 || gpsProbing()) return;
  lastCheck = now;
  if (!cfg.recording || g.asleep || cfg.gpsRx < 0) return;
  if (backoffMs && (int32_t)(now - nextTryMs) < 0) return;
  // Silence counts from the later of the last sentence and the last wake:
  // straight out of standby lastSentenceMs is old news, not a fault.
  uint32_t since = g.lastSentenceMs;
  if ((int32_t)(gpsWokeAtMs() - since) > 0) since = gpsWokeAtMs();
  if (g.detected && now - since <= 60000) { backoffMs = 0; return; }
  Serial.println("[gps] silent; re-opening the saved UART");
  wasProbing = gpsProbeStart(false);
}

void setup() {
  powerBootCheck();   // a short press while "off" returns to sleep here
  Serial.begin(115200);
  setCpuFrequencyMhz(80);   // plenty for this; Wi-Fi needs >= 80
  settingsLoad();
  recordReset();
  powerBegin();
  uiBegin();
  uiBootMessage("Starting", "fw " FW_VERSION);
  if (!storageBegin()) {
    // Not formatted (that would wipe the points): the status screen keeps
    // saying so until the user formats it from Menu > Storage or the console.
    uiBootMessage("Storage error!", "not logging; see Menu > Storage");
    delay(2000);
  }
  netBegin();
  applyTimezone();
  uiBootMessage("Looking for GPS...", cfg.gpsRx >= 0 ? "" : "first boot: auto-detecting pins");
  bool gpsOk = gpsBegin();
  if (!gpsOk) uiBootMessage("GPS not found", "check wiring; see trackerhw/README");
  Serial.printf("[boot] reset=%s fw %s id %s gps=%d rx=%d tx=%d baud=%lu ver=%s\n", lastResetReason(), FW_VERSION, hwId(), gpsOk,
                gpsInfo().rx, gpsInfo().tx, (unsigned long)gpsInfo().baud, gpsInfo().version);
  loggerReschedule();
  uiWake();
}

void loop() {
  gpsPoll();
  powerPoll();
  consolePoll();
  netPortalPoll();
  netApplyResults();
  loggerTick();
  gpsPoll();
  uiPoll();
  syncScheduler();
  bleTick();
  gpsProbeTick();
  gpsWatchdog();
  maybeSleep();
  delay(5);
}
