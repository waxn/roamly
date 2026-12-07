#include "net.h"
#include "config.h"
#include "settings.h"
#include "storage.h"
#include "power.h"
#include "gps.h"
#include "logger.h"
#include "ui.h"
#include <WiFi.h>
#include <HTTPClient.h>
#include <NetworkClientSecure.h>
#include <WebServer.h>
#include <DNSServer.h>
#include <ArduinoJson.h>
#include <esp_mac.h>
#include <sys/time.h>

static SyncStatus ss;
static char hwid[13] = "";
static volatile PairState pState = PAIR_IDLE;
static char pCode[16] = "";

// ── State shared with the network tasks ─────────────────────────────────────
// The sync/pair task runs beside the main loop, which owns cfg (the console,
// the setup hotspot and Bluetooth change it), NVS and the TZ environment. So
// a task works from a snapshot taken on the main loop when it starts, and
// hands its results back through `results`; netApplyResults() applies them
// on the main loop. The status messages are copied under a spinlock (plain
// memcpy, no heap inside it).
struct NetSnapshot {
  char     server[sizeof(cfg.server)];
  char     apiKey[sizeof(cfg.apiKey)];
  WifiCred wifi[MAX_WIFI];
  uint8_t  wifiCount;
};
static NetSnapshot snap;

struct NetResults {
  bool     time = false;        // tz + offset (+ maybe name and clock) arrived
  char     tzPosix[sizeof(cfg.tzPosix)];
  int32_t  tzOffsetS = 0;
  bool     name = false;
  char     deviceName[sizeof(cfg.deviceName)];
  uint32_t serverTime = 0;      // 0 = none
  uint32_t serverTimeAtMs = 0;  // millis() when it arrived (applied later)
  bool     key = false;         // pairing succeeded: store this key
  char     apiKey[sizeof(cfg.apiKey)];
};
static NetResults results;
static volatile bool resultsReady = false;

static portMUX_TYPE netMux = portMUX_INITIALIZER_UNLOCKED;
static char msgBuf[64] = "never", pMsgBuf[64] = "";

static void putText(char* dst, const char* src) {
  char tmp[64];
  strlcpy(tmp, src, sizeof tmp);
  portENTER_CRITICAL(&netMux);
  memcpy(dst, tmp, sizeof tmp);
  portEXIT_CRITICAL(&netMux);
}

static const char* getText(const char* src) {
  static char copy[2][64];   // one per message: both may be in one printf
  char* out = copy[src == msgBuf ? 0 : 1];
  portENTER_CRITICAL(&netMux);
  memcpy(out, src, 64);
  portEXIT_CRITICAL(&netMux);
  out[63] = 0;
  return out;
}

static void setPairMsg(const char* fmt, ...) {
  char b[64];
  va_list ap;
  va_start(ap, fmt);
  vsnprintf(b, sizeof b, fmt, ap);
  va_end(ap);
  putText(pMsgBuf, b);
}

void netApplyResults();

static void takeSnapshot() {
  // A finished task's results may not have been applied yet (it can end
  // after this loop pass's netApplyResults()): apply them first, or a new
  // pairing's key would be thrown away and the next sync use the old one.
  netApplyResults();
  strlcpy(snap.server, cfg.server, sizeof snap.server);
  strlcpy(snap.apiKey, cfg.apiKey, sizeof snap.apiKey);
  memcpy(snap.wifi, cfg.wifi, sizeof snap.wifi);
  snap.wifiCount = cfg.wifiCount;
  resultsReady = false;
  results = NetResults();
}

void netApplyResults() {
  if (!resultsReady || ss.running || pState == PAIR_RUNNING) return;   // only once the task is done with them
  resultsReady = false;
  if (results.key) strlcpy(cfg.apiKey, results.apiKey, sizeof cfg.apiKey);
  if (results.time) {
    strlcpy(cfg.tzPosix, results.tzPosix, sizeof cfg.tzPosix);
    cfg.tzOffsetS = results.tzOffsetS;
  }
  if (results.name) strlcpy(cfg.deviceName, results.deviceName, sizeof cfg.deviceName);
  if (results.key || results.time || results.name) settingsSave();
  // Only fall back to the server's clock when the GPS hasn't given us one.
  if (results.serverTime > 1700000000 && !gpsInfo().timeValid) {
    // The sync may have run for minutes since the hello that carried it.
    uint32_t aged = (millis() - results.serverTimeAtMs) / 1000;
    struct timeval tv = {(time_t)(results.serverTime + aged), 0};
    settimeofday(&tv, nullptr);
  }
  if (results.time) applyTimezone();
}

const char* hwId() { return hwid; }
SyncStatus& syncStatus() { return ss; }
const char* syncMessage() { return getText(msgBuf); }
PairState pairState() { return pState; }
const char* pairMessage() { return getText(pMsgBuf); }
void pairAcknowledge() { if (pState != PAIR_RUNNING) pState = PAIR_IDLE; }

void netBegin() {
  uint8_t mac[6];
  esp_read_mac(mac, ESP_MAC_WIFI_STA);
  snprintf(hwid, sizeof hwid, "%02X%02X%02X%02X%02X%02X", mac[0], mac[1], mac[2], mac[3], mac[4], mac[5]);
  WiFi.persistent(false);
  WiFi.mode(WIFI_OFF);
}

// ── Wi-Fi ───────────────────────────────────────────────────────────────────
static bool wifiConnect(char* err, size_t n) {
  if (!snap.wifiCount) { snprintf(err, n, "no Wi-Fi saved"); return false; }
  WiFi.mode(WIFI_STA);
  WiFi.setSleep(false);
  int found = WiFi.scanNetworks(false, true);
  // Known networks in descending signal order; ones the scan missed (hidden,
  // or a scan that came back short) are still tried, last.
  int order[MAX_WIFI], rssi[MAX_WIFI], cnt = 0;
  for (int k = 0; k < snap.wifiCount; k++) {
    int best = -1000;
    for (int i = 0; i < found; i++) if (WiFi.SSID(i) == snap.wifi[k].ssid && WiFi.RSSI(i) > best) best = WiFi.RSSI(i);
    order[cnt] = k; rssi[cnt] = best; cnt++;
  }
  WiFi.scanDelete();
  for (int a = 0; a < cnt; a++) for (int b = a + 1; b < cnt; b++)
    if (rssi[b] > rssi[a]) { std::swap(order[a], order[b]); std::swap(rssi[a], rssi[b]); }
  for (int a = 0; a < cnt; a++) {
    const WifiCred& w = snap.wifi[order[a]];
    WiFi.begin(w.ssid, w.pass);
    uint32_t t0 = millis();
    while (WiFi.status() != WL_CONNECTED && millis() - t0 < WIFI_CONNECT_MS) delay(100);
    if (WiFi.status() == WL_CONNECTED) { ss.rssi = WiFi.RSSI(); return true; }
    WiFi.disconnect();
  }
  snprintf(err, n, "Wi-Fi: couldn't join");
  return false;
}

static void wifiOff() {
  WiFi.disconnect(true);
  WiFi.mode(WIFI_OFF);
}

// ── HTTP ────────────────────────────────────────────────────────────────────
static String baseUrl() {
  String s = snap.server;
  s.trim();
  while (s.endsWith("/")) s.remove(s.length() - 1);
  if (!s.startsWith("http://") && !s.startsWith("https://")) s = "https://" + s;
  return s;
}

// The connection outlives individual requests: a TLS handshake costs seconds,
// and a sync is dozens of requests to one host. Only one network task runs at
// a time, so a single session is enough; httpClose() ends it.
static HTTPClient http;
static NetworkClientSecure tls;
static NetworkClient plain;
static bool tlsReady = false;

static void httpClose() {
  http.end();
  tls.stop();
  plain.stop();
}

// One request. Returns the HTTP status (negative = transport error).
static int request(const char* method, const String& path, const String& body, String& resp, bool auth) {
  String url = baseUrl() + path;
  bool https = url.startsWith("https://");
  if (https && !tlsReady) {
    tls.useBuiltinCACertBundle();   // Mozilla roots compiled into the core
    tls.setHandshakeTimeout(HTTP_TIMEOUT_MS / 1000);
    tlsReady = true;
  }
  bool ok = https ? http.begin(tls, url) : http.begin(plain, url);
  if (!ok) return -100;
  http.setTimeout(HTTP_TIMEOUT_MS);
  http.setReuse(true);
  http.addHeader("X-Roamly-Client", "tracker/" FW_VERSION);
  if (auth) http.addHeader("Authorization", String("Bearer ") + snap.apiKey);
  int code;
  if (strcmp(method, "POST") == 0) {
    http.addHeader("Content-Type", "application/json");
    code = http.POST(body);
  } else {
    code = http.GET();
  }
  resp = code > 0 ? http.getString() : String(http.errorToString(code));
  if (code <= 0) httpClose();   // a broken connection must not be reused
  return code;
}

// Called on the network task: only records the server's zone, name and
// clock; netApplyResults() applies them on the main loop.
static void takeTime(JsonDocument& d) {
  if (d["tz"].is<const char*>() && strlen(d["tz"]) > 0) strlcpy(results.tzPosix, d["tz"], sizeof results.tzPosix);
  else results.tzPosix[0] = 0;
  results.tzOffsetS = d["utc_offset_s"] | 0;
  results.time = true;
  if (d["name"].is<const char*>()) {
    strlcpy(results.deviceName, d["name"], sizeof results.deviceName);
    results.name = true;
  }
  results.serverTime = d["server_time"] | 0;
  results.serverTimeAtMs = millis();
  resultsReady = true;
}

static void setMsg(const char* fmt, ...) {
  char b[64];
  va_list ap;
  va_start(ap, fmt);
  vsnprintf(b, sizeof b, fmt, ap);
  va_end(ap);
  putText(msgBuf, b);
  Serial.printf("[sync] %s\n", b);
}

static void statusJson(JsonObject st) {
  const PowerInfo& p = powerInfo();
  StorageStats s = storageStats();
  if (p.batteryPresent) { st["battery"] = roundf(p.percent * 10) / 10; st["voltage"] = roundf(p.voltage * 1000) / 1000; }
  st["charging"] = p.state == PWR_CHARGING;
  st["stored"] = (int)s.pending;
  st["quarantined"] = (int)s.quarantined;
  st["free_kb"] = (int)s.freeKb;
  st["uptime_s"] = (int)(millis() / 1000);
  st["gps_mode"] = cfg.gpsMode == GPS_ACCURATE ? "accurate" : cfg.gpsMode == GPS_LOWPOWER ? "low_power" : "balanced";
  st["interval_s"] = (int)loggerIntervalS();   // resolved, when Adaptive
  st["rssi"] = ss.rssi;
  st["boots"] = (int)bootCount();
  st["fw"] = FW_VERSION;
}

// ── Network task plumbing ───────────────────────────────────────────────────
// A TLS handshake is seconds of uninterrupted big-number maths. At priority 1
// that starved core 0's idle task, and the task watchdog rebooted the tracker
// mid-handshake on every sync. Network tasks therefore run at idle priority
// (time-sliced with IDLE0, so the watchdog stays fed) and at full clock, which
// only costs battery during a sync (automatic syncs only run on external power).
// False if the task couldn't be created (out of heap): nothing runs then.
static bool startNetTask(TaskFunction_t fn, const char* name) {
  setCpuFrequencyMhz(240);
  if (xTaskCreatePinnedToCore(fn, name, 16384, nullptr, tskIDLE_PRIORITY, nullptr, 0) == pdPASS) return true;
  setCpuFrequencyMhz(80);
  Serial.printf("[net] couldn't start the %s task (free heap %lu)\n", name, (unsigned long)ESP.getFreeHeap());
  return false;
}

// ── Sync task ───────────────────────────────────────────────────────────────
static PointRec batchBuf[UPLOAD_BATCH];
static PointRec rejBuf[UPLOAD_BATCH];
static uint16_t slotEnd[UPLOAD_BATCH];

// A point the server keeps leaving unaccounted for (neither confirmed nor
// rejected) would otherwise hold back everything recorded after it, forever.
// After STUCK_SYNCS sync runs that each ended on it, it is moved to the
// quarantine file (kept on flash, like a refused point) and the queue moves on.
static constexpr uint8_t STUCK_SYNCS = 3;
static uint32_t stuckSeq = 0;
static uint8_t stuckRuns = 0;

// Sends batchBuf[0..n). On a usable reply, `accounted` is how many points from
// the start of the batch the server confirmed or rejected without a gap (only
// that prefix can leave flash: the log is retired in order), and the rejected
// ones among them are in rejBuf[0..nRej). Returns false if the request itself
// failed.
static bool uploadBatch(int n, uint32_t batchId, int& accounted, int& nRej, bool& fatal) {
  JsonDocument doc;
  doc["batch_id"] = batchId;
  statusJson(doc["status"].to<JsonObject>());
  JsonArray arr = doc["points"].to<JsonArray>();
  char num[24];
  for (int i = 0; i < n; i++) {
    const PointRec& r = batchBuf[i];
    JsonObject o = arr.add<JsonObject>();
    o["seq"] = r.seq;
    o["t"] = r.t;
    // Fixed 7 decimals: exactly what was stored, so the server's read-back
    // comparison (rounded to 7 places) matches byte for byte.
    snprintf(num, sizeof num, "%.7f", r.latE7 / 1e7); o["lat"] = serialized(String(num));
    snprintf(num, sizeof num, "%.7f", r.lonE7 / 1e7); o["lon"] = serialized(String(num));
    if (r.altCm != INT32_MIN) o["alt"] = r.altCm / 100.0;
    if (r.accDm != 0xFFFF) o["acc"] = r.accDm / 10.0;
    if (r.spdCms != 0xFFFF) o["spd"] = r.spdCms / 100.0;
    if (r.crsCdeg != 0xFFFF) o["crs"] = r.crsCdeg / 100.0;
    o["sats"] = r.sats;
    o["hdop"] = r.hdopX10 / 10.0;
    if (r.batt != 0xFF) o["batt"] = r.batt;
  }
  String body;
  serializeJson(doc, body);
  String resp;
  int code = request("POST", "/api/hw/upload/", body, resp, true);
  nRej = 0;
  accounted = 0;
  if (code == 401) { ss.unpaired = true; fatal = true; setMsg("unpaired by server"); return false; }
  if (code != 200) { setMsg("upload HTTP %d", code); return false; }
  JsonDocument rd;
  if (deserializeJson(rd, resp)) { setMsg("upload: bad JSON"); return false; }
  if (strcmp(rd["status"] | "", "ok") != 0) { setMsg("upload: not ok"); return false; }
  // Every point we sent must come back as confirmed or rejected. Anything
  // else means the server can't vouch for it, and it stays on flash.
  JsonArray conf = rd["confirmed"], rej = rd["rejected"];
  for (int i = 0; i < n; i++) {
    uint32_t seq = batchBuf[i].seq;
    bool ok = false;
    for (JsonVariant v : conf) if (v.as<uint32_t>() == seq) { ok = true; break; }
    if (!ok) {
      for (JsonObject o : rej) if ((o["seq"] | 0u) == seq) {
        Serial.printf("[sync] seq %lu rejected: %s\n", (unsigned long)seq, (const char*)(o["reason"] | "?"));
        rejBuf[nRej++] = batchBuf[i]; ok = true; break;
      }
    }
    if (!ok) break;   // the first gap ends what can be committed
    accounted++;
  }
  if (accounted != n) setMsg("server confirmed %d/%d", accounted, n);
  return true;
}

static void syncTask(void*) {
  char err[64] = "";
  ss.sent = 0;
  ss.total = storageStats().pending;
  bool ok = false;
  do {
    setMsg("connecting Wi-Fi");
    if (!wifiConnect(err, sizeof err)) { setMsg("%s", err); break; }
    setMsg("checking server");
    String resp;
    int code = request("GET", "/api/hw/hello/", "", resp, true);
    if (code == 401) { ss.unpaired = true; setMsg("unpaired by server"); break; }
    if (code == 404) { setMsg("server lacks tracker API"); break; }
    if (code != 200) { setMsg("server HTTP %d", code); break; }
    JsonDocument hd;
    if (deserializeJson(hd, resp) || strcmp(hd["status"] | "", "ok") != 0) { setMsg("server: bad hello"); break; }
    ss.unpaired = false;
    takeTime(hd);

    uint32_t batchId = millis();
    bool failed = false;
    bool sentAny = false;
    for (;;) {
      int consumed = 0;
      int n = storagePeek(batchBuf, UPLOAD_BATCH, consumed, slotEnd);
      if (consumed == 0) break;
      if (n == 0) {   // only corrupt records
        if (!storageCommit(consumed, 0, nullptr, 0)) { setMsg("flash commit failed"); failed = true; break; }
        continue;
      }
      bool fatal = false, replied = false;
      int accounted = 0, nRej = 0;
      for (int attempt = 0; attempt < 3 && !fatal; attempt++) {
        setMsg("uploading %lu/%lu", (unsigned long)ss.sent, (unsigned long)ss.total);
        replied = uploadBatch(n, batchId, accounted, nRej, fatal);
        // Any progress is committed below and the rest re-sent from there;
        // only a batch whose very first point is unaccounted is retried as is.
        if (replied && accounted > 0) break;
        if (!fatal && attempt < 2) delay(1500 * (attempt + 1));
      }
      batchId++;
      if (fatal || !replied) { failed = true; break; }   // a network or server fault, not this point
      if (accounted == 0) {
        uint32_t seq = batchBuf[0].seq;
        if (seq == stuckSeq) stuckRuns++;
        else { stuckSeq = seq; stuckRuns = 1; }
        if (stuckRuns < STUCK_SYNCS) { failed = true; break; }
        // Set it aside (kept in /quarantine.bin) so the points behind it flow.
        Serial.printf("[sync] seq %lu unaccounted in %u syncs: quarantined\n", (unsigned long)seq, STUCK_SYNCS);
        if (!storageCommit(slotEnd[0], 1, &batchBuf[0], 1)) { setMsg("flash commit failed"); failed = true; break; }
        stuckSeq = 0;
        stuckRuns = 0;
        continue;
      }
      // Commit only the accounted-for prefix; the rest is read again next.
      if (!storageCommit(slotEnd[accounted - 1], accounted, rejBuf, nRej)) { setMsg("flash commit failed"); failed = true; break; }
      ss.sent += accounted;
      sentAny = true;
    }
    if (failed) break;
    if (!sentAny) {
      // Nothing to send: still report status so Settings shows the battery.
      int accounted, nRej; bool fatal = false;
      uploadBatch(0, batchId, accounted, nRej, fatal);
    }
    ok = true;
    setMsg(ss.sent ? "uploaded %lu" : "up to date", (unsigned long)ss.sent);
  } while (false);
  httpClose();
  wifiOff();
  ss.lastOk = ok;
  if (ok) { ss.fails = 0; ss.lastOkUnix = time(nullptr); }
  else if (ss.fails < 250) ss.fails++;
  setCpuFrequencyMhz(80);
  ss.running = false;
  vTaskDelete(nullptr);
}

bool netCanSync(char* why, size_t n) {
  if (!storageOk()) { snprintf(why, n, "storage error"); return false; }
  if (!cfg.server[0]) { snprintf(why, n, "no server set"); return false; }
  if (!cfg.apiKey[0]) { snprintf(why, n, "not paired"); return false; }
  if (!cfg.wifiCount) { snprintf(why, n, "no Wi-Fi saved"); return false; }
  if (netPortalActive()) { snprintf(why, n, "setup hotspot on"); return false; }
  return true;
}

bool netStartSync(bool manual) {
  if (ss.running || pState == PAIR_RUNNING) return false;
  // A deliberate sync wins over a setup hotspot left running in the
  // background (it outlives its screen); the automatic one waits for it.
  if (manual && netPortalActive()) netPortalStop();
  char why[40];
  if (!netCanSync(why, sizeof why)) { if (manual) setMsg("%s", why); return false; }
  takeSnapshot();
  ss.running = true;
  ss.lastAttemptMs = millis();
  if (!startNetTask(syncTask, "sync")) {
    // Counted as a failed run, so the automatic retry backs off.
    setMsg("out of memory");
    ss.lastOk = false;
    if (ss.fails < 250) ss.fails++;
    ss.running = false;
    return false;
  }
  return true;
}

// ── Pairing ─────────────────────────────────────────────────────────────────
static void pairTask(void*) {
  char err[64] = "";
  do {
    setPairMsg("connecting Wi-Fi");
    if (!wifiConnect(err, sizeof err)) { setPairMsg("%s", err); pState = PAIR_FAIL; break; }
    setPairMsg("contacting server");
    JsonDocument d;
    d["code"] = pCode;
    d["hw_id"] = hwid;
    d["model"] = HW_MODEL;
    d["fw"] = FW_VERSION;
    String body, resp;
    serializeJson(d, body);
    int code = request("POST", "/api/hw/pair/claim/", body, resp, false);
    if (code == 404 && resp.indexOf("bad_code") >= 0) { setPairMsg("wrong or expired code"); pState = PAIR_FAIL; break; }
    if (code == 429) { setPairMsg("too many tries, wait"); pState = PAIR_FAIL; break; }
    if (code != 200) { setPairMsg("server HTTP %d", code); pState = PAIR_FAIL; break; }
    JsonDocument rd;
    if (deserializeJson(rd, resp) || !rd["api_key"].is<const char*>()) { setPairMsg("bad server reply"); pState = PAIR_FAIL; break; }
    // Handed to the main loop (netApplyResults), which stores it.
    strlcpy(results.apiKey, rd["api_key"], sizeof results.apiKey);
    results.key = true;
    takeTime(rd);
    ss.unpaired = false;
    setPairMsg("paired as %s", results.name ? results.deviceName : "tracker");
    pState = PAIR_OK;
  } while (false);
  httpClose();
  wifiOff();
  setCpuFrequencyMhz(80);
  if (pState == PAIR_RUNNING) pState = PAIR_FAIL;
  vTaskDelete(nullptr);
}

void netStartPair(const char* code) {
  if (pState == PAIR_RUNNING || ss.running) return;
  if (netPortalActive()) netPortalStop();
  strlcpy(pCode, code, sizeof pCode);
  if (!cfg.server[0] || !cfg.wifiCount) {
    setPairMsg("set Wi-Fi + server first");
    pState = PAIR_FAIL;
    return;
  }
  takeSnapshot();
  pState = PAIR_RUNNING;
  if (!startNetTask(pairTask, "pair")) {
    setPairMsg("out of memory, try again");
    pState = PAIR_FAIL;
  }
}

// ── Setup hotspot ───────────────────────────────────────────────────────────
static WebServer* web = nullptr;
static DNSServer* dns = nullptr;
static char apSsid[24], apPass[12];
static uint32_t portalStartMs = 0;

const char* portalSsid() { return apSsid; }
const char* portalPass() { return apPass; }
bool netPortalActive() { return web != nullptr; }

// HTML-escapes text for an element body or an attribute in either quote
// style (the server URL sits in value='...').
static String esc(const String& s) {
  String o;
  for (char c : s) {
    if (c == '<') o += "&lt;"; else if (c == '>') o += "&gt;"; else if (c == '&') o += "&amp;";
    else if (c == '"') o += "&quot;"; else if (c == '\'') o += "&#39;"; else o += c;
  }
  return o;
}

static void sendPage(const String& note = "") {
  String h = F("<!doctype html><meta name=viewport content='width=device-width,initial-scale=1'>"
               "<title>Roamly tracker</title><style>body{font:15px system-ui;background:#16130f;color:#e9e2d6;max-width:560px;margin:auto;padding:16px}"
               "input,button{font:inherit;padding:8px;margin:4px 0;width:100%;box-sizing:border-box;background:#221d17;color:#e9e2d6;border:1px solid #4a4036}"
               "button{background:#e8763d;color:#16130f;border:0;font-weight:600}h1{font-size:20px}h2{font-size:16px;margin-top:22px}"
               ".n{padding:6px 0;border-bottom:1px solid #3a322a;display:flex;justify-content:space-between;align-items:center}a{color:#e8763d}.m{color:#a89a88;font-size:13px}"
               ".n form{margin:0}.n button{width:auto;margin:0;padding:2px 10px;background:none;color:#e8763d;border:1px solid #4a4036;font-weight:400}</style>"
               "<h1>Roamly tracker setup</h1>");
  h += "<p class=m>Tracker ID " + String(hwid) + " · firmware " FW_VERSION "</p>";
  if (note.length()) h += "<p><b>" + esc(note) + "</b></p>";
  h += F("<h2>Roamly server</h2><form method=post action=/server><input name=url placeholder='https://roamly.example.com' value='");
  h += esc(cfg.server);
  h += F("'><button>Save server</button></form><h2>Wi-Fi networks</h2>");
  for (int i = 0; i < cfg.wifiCount; i++)
    // A POST form, not a link: a GET that deletes can be fired by a prefetch
    // or any page the phone loads while joined to the hotspot.
    h += "<div class=n><span>" + esc(cfg.wifi[i].ssid) + "</span><form method=post action=/del><input type=hidden name=i value=" +
         String(i) + "><button>remove</button></form></div>";
  if (!cfg.wifiCount) h += F("<p class=m>None saved yet.</p>");
  h += F("<form method=post action=/wifi><input name=ssid placeholder='Network name' list=nets>"
         "<input name=pass type=password placeholder='Password'><button>Add network</button></form><datalist id=nets>");
  int n = WiFi.scanComplete();
  for (int i = 0; i < n; i++) h += "<option value=\"" + esc(WiFi.SSID(i)) + "\">";
  h += F("</datalist><h2>Pairing</h2><p class=m>");
  h += cfg.apiKey[0] ? "Paired as " + esc(cfg.deviceName) : String("Not paired. After saving the above, exit this hotspot on the tracker and choose Pair with Roamly.");
  h += F("</p><p class=m>Up to 5 networks are kept; the tracker syncs on its own while charging, and whenever you choose Sync now.</p>");
  web->send(200, "text/html", h);
}

bool netPortalStart() {
  if (web) return true;
  uint32_t r = esp_random();
  snprintf(apSsid, sizeof apSsid, "Roamly-%s", hwid + 8);
  snprintf(apPass, sizeof apPass, "%08lu", (unsigned long)(r % 100000000UL));
  WiFi.mode(WIFI_AP_STA);
  WiFi.softAP(apSsid, apPass);
  WiFi.scanNetworks(true);   // async: fills the network-name suggestions
  dns = new DNSServer();
  dns->start(53, "*", WiFi.softAPIP());
  web = new WebServer(80);
  web->on("/", HTTP_GET, [] { sendPage(); });
  web->on("/server", HTTP_POST, [] {
    String u = web->arg("url");
    u.trim();
    if (u.length() && u.length() < sizeof(cfg.server)) {
      if (!u.startsWith("http://") && !u.startsWith("https://")) u = "https://" + u;
      if (strcmp(u.c_str(), cfg.server) != 0) cfg.apiKey[0] = 0;   // a new server needs a new pairing
      strlcpy(cfg.server, u.c_str(), sizeof cfg.server);
      settingsSave();
      sendPage("Server saved.");
    } else sendPage("That address is too long or empty.");
  });
  web->on("/wifi", HTTP_POST, [] {
    sendPage(addWifi(web->arg("ssid").c_str(), web->arg("pass").c_str()) ? "Network saved." : "Couldn't save that network.");
  });
  web->on("/del", HTTP_POST, [] { sendPage(removeWifi(web->arg("i").toInt()) ? "Removed." : "Not found."); });
  web->onNotFound([] {   // captive portal: send every stray URL to the form
    web->sendHeader("Location", String("http://") + WiFi.softAPIP().toString() + "/", true);
    web->send(302, "text/plain", "");
  });
  web->begin();
  portalStartMs = millis();
  return true;
}

void netPortalStop() {
  if (!web) return;
  web->stop();
  delete web; web = nullptr;
  dns->stop();
  delete dns; dns = nullptr;
  WiFi.softAPdisconnect(true);
  wifiOff();
}

void netPortalPoll() {
  if (!web) return;
  dns->processNextRequest();
  web->handleClient();
  if (millis() - portalStartMs > PORTAL_TIMEOUT_MS) netPortalStop();
}
