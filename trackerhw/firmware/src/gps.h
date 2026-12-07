// Seeed L76K GNSS module for XIAO (Quectel L76K, CASIC protocol): NMEA
// parsing, $PCAS configuration, STANDBY/RESET pins, auto-detect.
#pragma once
#include <Arduino.h>

struct GpsFix {
  bool     valid = false;
  uint32_t atMs = 0;        // millis() when this fix was parsed
  uint32_t unix = 0;        // GNSS UTC time of the fix
  double   lat = 0, lon = 0;
  float    altM = NAN;
  float    accM = NAN;      // estimated horizontal accuracy: HDOP x UERE (the L76K sends no GST)
  float    spdMs = NAN;
  float    crsDeg = NAN;
  uint8_t  sats = 0;        // used in the fix
  float    hdop = NAN;
  uint8_t  fixType = 0;     // 1 none, 2 = 2D, 3 = 3D (GSA)
};

struct GpsInfo {
  bool     detected = false;
  bool     configured = false;   // the module's output changed to what we asked for
  bool     saved = false;        // configuration saved to the module's flash ($PCAS00)
  int      rx = -1, tx = -1;
  uint32_t baud = 0;
  uint32_t bytes = 0, sentences = 0, badChecksum = 0;
  uint8_t  inView = 0;           // all constellations together
  uint8_t  inViewGps = 0, inViewBds = 0, inViewGlo = 0;
  uint8_t  tracked = 0;          // satellites with SNR > 0
  uint8_t  bestSnr = 0;
  float    avgTop4Snr = 0;
  uint32_t lastSentenceMs = 0;
  uint32_t ttffMs = 0;           // time to first fix since power-up / wake
  bool     timeValid = false;
  bool     asleep = false;       // STANDBY pin held low
  uint32_t awakeMs = 0;          // total time with STANDBY high (duty-cycle measurement)
  uint32_t sinceMs = 0;          // when awakeMs started counting
  char     version[40] = "";
  char     aid[48] = "not sent";  // last AID-INI result, for the console
};

bool gpsBegin();                 // wake, detect (if needed), configure
void gpsPoll();                  // feed UART bytes to the parsers; call often
const GpsFix& gpsLatest();       // most recent fix (check .valid/.atMs)
GpsInfo& gpsInfo();
bool gpsApplyMode(uint8_t mode, uint16_t intervalS);
void gpsStandby();               // STANDBY low: ~0.36 mA, keeps time + ephemeris
void gpsWake();                  // STANDBY high
uint32_t gpsWakeLeadMs();
float gpsDuty();                 // fraction of time awake since gpsDutyReset()
void gpsDutyReset();        // how long before a fix window to wake it (0 = never sleep it)
void gpsReset(bool cold);        // $PCAS10 hot / cold start
void gpsHardReset();             // pulse the RESET pin
bool gpsAid();                   // send a time/position hint (AID-INI); true if ACKed
void gpsSetRawEcho(Stream* s);   // mirror NMEA to a stream (console "gps raw")
bool gpsDetect(bool verbose);    // blocking scan (boot only: tens of seconds)
uint32_t gpsWokeAtMs();          // millis() of the last wake / power-up

// Non-blocking re-probe, stepped by gpsProbeTick() from the main loop while
// gpsPoll() keeps parsing. `scan` = the full pin/baud search (console
// "gps detect"); otherwise only the saved pins are re-opened (the silence
// watchdog). The saved pins are only replaced once a new set has answered.
bool gpsProbeStart(bool scan);   // false if one is already running
void gpsProbeTick();
bool gpsProbing();
const char* gpsProbeStatus();    // "idle", "scanning rx=.. @..", "found ..", "not found"
