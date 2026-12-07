// Persistent settings (NVS via Preferences).
#pragma once
#include <Arduino.h>

enum GpsMode : uint8_t { GPS_ACCURATE = 0, GPS_BALANCED = 1, GPS_LOWPOWER = 2 };

static constexpr int MAX_WIFI = 5;

struct WifiCred {
  char ssid[33];
  char pass[65];
};

// Saved to NVS as one blob. ONLY APPEND new fields at the end: settingsLoad()
// reads an older, shorter record as a prefix of this layout.
struct Settings {
  // user-facing (menu)
  uint16_t screenTimeoutS = 5;
  uint16_t intervalS      = 0;      // 0 = adaptive (60/30/10 s by speed)
  uint8_t  gpsMode        = GPS_BALANCED;
  uint16_t minAccM        = 0;      // 0 = keep every fix
  bool     imperial       = false;
  bool     clock24        = true;
  bool     tzAuto         = true;
  int16_t  tzManualMin    = 0;      // used when !tzAuto, minutes east of UTC
  uint8_t  brightness     = 100;    // %
  bool     flip           = false;
  bool     autoSync       = true;
  uint16_t battMah        = 1500;
  bool     recording      = true;

  // provisioning
  char     server[128]    = "";
  char     apiKey[80]     = "";
  char     deviceName[64] = "";
  WifiCred wifi[MAX_WIFI] = {};
  uint8_t  wifiCount      = 0;

  // learned
  char     tzPosix[64]    = "UTC0";
  int32_t  tzOffsetS      = 0;
  int8_t   gpsRx          = -1;     // -1 = not yet detected
  int8_t   gpsTx          = -1;
  uint32_t gpsBaud        = 0;
  uint8_t  gpsLed         = 1;      // unused since the L76K (was the NEO-6M's LED config); kept for layout
  uint8_t  gpsCfgSaved    = 0;      // L76K config written to its flash ($PCAS00)
  // Last known position, for the GPS start-up hint (AID-INI). Saved at most
  // every 30 min so it survives a power loss without wearing the flash.
  int32_t  lastLatE7      = 0;
  int32_t  lastLonE7      = 0;
  int16_t  lastAltM       = 0;
  uint32_t lastPosUnix    = 0;      // 0 = no position saved yet
  // Bluetooth (phone link / hand-off)
  uint16_t bleIntervalS   = 60;     // advertise a short window this often; 0 = Bluetooth off
  uint8_t  handoff        = 0;      // when the phone is near: 0 = tracker records, 1 = phone records
};

extern Settings cfg;

void settingsLoad();
void settingsSave();
bool isPaired();
bool addWifi(const char* ssid, const char* pass);
bool removeWifi(int idx);

// Monotonic point sequence numbers. Persisted in steps so NVS isn't written on
// every point; a reboot skips ahead by a step, leaving a harmless gap.
uint32_t nextSeq();
uint32_t bootCount();

// Set once the point log has mounted on this tracker: from then on a failed
// mount is an error to report, never a reason to format (storage.cpp).
bool fsEverMounted();
void markFsMounted();

void recordReset();                 // call once at boot, after settingsLoad()
const char* lastResetReason();
uint32_t crashCount();              // crashes + watchdogs + brownouts, ever
void resetSummary(char* out, size_t n);
