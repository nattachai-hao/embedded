#include <WiFi.h>
#include <HTTPClient.h>
#include <ArduinoJson.h>
#include <DHT.h>
// Kept unconditional (like the plan's snippet): B1_LAN_ONLY compiles the whole
// gateway *path* out, but the library stays linked in so the build is simple
// and the .ino preprocessor never sees a type it cannot resolve.
#include <WebSocketsClient.h>
#include <HTTPUpdate.h>
#include <WiFiClientSecure.h>

// ===== Wi-Fi + demo-day addresses =====
// Everything a demo day might need lives in WiFiSecrets.h (git-ignored).
// The fallback below keeps a fresh checkout compiling with placeholders.
#if __has_include("WiFiSecrets.h")
#include "WiFiSecrets.h"
#else
#define WIFI_SSID        "YOUR_WIFI_NAME"
#define WIFI_PASSWORD    "YOUR_WIFI_PASSWORD"
#define GW_HOST          "env-gw.siravidthongsook.net"
#define OTA_HOST_URL     "https://env-ota.siravidthongsook.net"
#define BOARD2_STATIC_IP "172.30.129.241"
#define BOARD2_LAN_IP    BOARD2_STATIC_IP
//#define B1_LAN_ONLY    1   // worst case: no outbound internet all day
#endif

// Gateway is reached over the tunnel, so the TLS port is always 443.
#ifndef GW_PORT
#define GW_PORT 443
#endif
#ifndef GW_PATH
#define GW_PATH "/ws/board1"
#endif
#ifndef FIRMWARE_VERSION
#define FIRMWARE_VERSION "1.0.0"
#endif
#ifndef FIRMWARE_BOARD_ID
#define FIRMWARE_BOARD_ID "board1"
#endif

// ===== OTA (pull side) =====
// The manifest key this board compares against is FIRMWARE_BOARD_ID, so Board 1
// and Board 2 update independently — no lockstep versioning.
// Demo build: -DOTA_DEMO_FAST=1 shortens the poll to 1 min for a live update.
#if defined(OTA_DEMO_FAST) && OTA_DEMO_FAST
const unsigned long OTA_CHECK_INTERVAL_MS = 60UL * 1000UL;
#else
const unsigned long OTA_CHECK_INTERVAL_MS = 10UL * 60UL * 1000UL;
#endif

// Every OTA network call is time-boxed. A site Wi-Fi without internet must cost
// one failed check, never a stuck loop.
const int OTA_CONNECT_TIMEOUT_MS = 3000;
const int OTA_HTTP_TIMEOUT_MS = 4000;
const int OTA_UPDATE_TIMEOUT_MS = 15000;   // big image over a tunnel RTT
const unsigned long OTA_TLS_HANDSHAKE_TIMEOUT_S = 4;

// IP ของบอร์ดเพื่อนที่รับข้อมูล — legacy backup path only
const char* serverURL = "http://" BOARD2_LAN_IP "/api/sensors";

// ===== ขาเซนเซอร์ =====
#define DHT_PIN 32
#define DHT_TYPE DHT22
#define PIR_PIN 26

// KY-018: S -> GPIO34, + -> 3.3V, - -> GND
const int LIGHT_PIN = 34;

// ระดับแสงอ้างอิง 0-100 ไม่ใช่หน่วย lux จริง
const int DARK_VALUE = 4095;
const int BRIGHT_VALUE = 2000;

int lightLevel = 0;

// Last plausible DHT22 sample. The sensor on the bench reads a few frames then
// dies, so a failed read re-sends this instead of muting the whole tick.
float lastGoodTemperature = 0;
float lastGoodHumidity = 0;

DHT dht(DHT_PIN, DHT_TYPE);

// dht.read() holds interrupts off while it spins waiting for the sensor's
// pulses. A data line that misbehaves (nothing wired, a short, a weak pull-up)
// therefore panics the board on the interrupt watchdog instead of returning
// false, so presence is decided here first.
//
// A real frame is 40 bits: each bit is a ~50 us low followed by a ~26 us (0) or
// ~70 us (1) high. Counting the 50 us-class lows separates a sensor from a
// floating pin's chatter, which produces only a few-microsecond edges.
bool dhtPing() {
  pinMode(DHT_PIN, OUTPUT);
  digitalWrite(DHT_PIN, LOW);
  delayMicroseconds(1100);            // start signal, >1 ms
  pinMode(DHT_PIN, INPUT_PULLUP);

  int frameLows = 0;
  int last = HIGH;
  unsigned long edgeAt = micros();
  unsigned long start = micros();
  while (micros() - start < 8000) {
    const int now = digitalRead(DHT_PIN);
    if (now != last) {
      if (last == LOW) {                       // a low pulse just ended
        const unsigned long width = micros() - edgeAt;
        if (width >= 35 && width <= 110) {
          frameLows++;
        }
      }
      edgeAt = micros();
      last = now;
    }
  }

  pinMode(DHT_PIN, INPUT_PULLUP);
  return frameLows >= 20;             // 40 bits: half the frame is plenty
}

bool dhtPresent = false;

// While no sensor answers, re-probe now and then so plugging one in starts
// telemetry without a power cycle.
const unsigned long DHT_PROBE_INTERVAL_MS = 30000;
unsigned long lastDhtProbe = 0;

// อ่านและส่งข้อมูลทุก 2 วินาที
unsigned long lastSendTime = 0;
const unsigned long SEND_INTERVAL = 2000;

void connectWiFi() {
  Serial.print("Connecting WiFi");

  WiFi.begin(WIFI_SSID, WIFI_PASSWORD);
#ifdef WIFI_DNS
  {  // hotspot/carrier DNS can serve stale NXDOMAIN for new domains — override it
    IPAddress dnsIp;
    if (dnsIp.fromString(WIFI_DNS)) WiFi.config(INADDR_NONE, INADDR_NONE, INADDR_NONE, dnsIp);
  }
#endif
  unsigned long startTime = millis();

  while (WiFi.status() != WL_CONNECTED &&
         millis() - startTime < 20000) {
    delay(500);
    Serial.print(".");
  }

  Serial.println();

  if (WiFi.status() == WL_CONNECTED) {
    Serial.print("Sender IP: ");
    Serial.println(WiFi.localIP());
  } else {
    Serial.println("WiFi connection failed");
  }
}

// ===== Primary transport: outbound WS to the gateway =====
// B1_LAN_ONLY compiles this whole block out: legacy direct POST only.
#if !B1_LAN_ONLY
WebSocketsClient gwSocket;
bool gwStarted = false;

void gwEvent(WStype_t type, uint8_t *payload, size_t len) {
  (void)payload;
  (void)len;

  switch (type) {
    case WStype_CONNECTED: {
      // The gateway keys the relay on "board": its /ws/board1 route forwards
      // this socket's payloads to whoever holds /ws/board2.
      JsonDocument hello;
      hello["type"] = "hello";
      hello["board"] = "board1";
      hello["fw"] = FIRMWARE_VERSION;

      String out;
      serializeJson(hello, out);
      gwSocket.sendTXT(out);

      Serial.println("Gateway connected");
      break;
    }

    case WStype_DISCONNECTED:
      Serial.println("Gateway disconnected");
      break;

    default:
      break;
  }
}

// Drives connect/reconnect/heartbeat; called every loop iteration.
void gwLoop() {
  if (WiFi.status() == WL_CONNECTED) {
    if (!gwStarted) {
      gwSocket.onEvent(gwEvent);
      gwSocket.beginSSL(GW_HOST, GW_PORT, GW_PATH);  // wss through the tunnel
      // No fingerprint/CA given: arduinoWebSockets calls setInsecure()
      // internally on ESP32. Course build; pin the CA later.
      gwSocket.setReconnectInterval(5000);
      gwSocket.enableHeartbeat(15000, 3000, 2);
      gwStarted = true;
    }

    gwSocket.loop();
  }
  else if (gwStarted) {
    gwSocket.disconnect();
    gwStarted = false;
  }
}

// true while the gateway socket is alive; false means "use the legacy POST".
// Not static: the .ino preprocessor hoists a prototype above the B1_LAN_ONLY
// guard, and a static prototype with no definition warns in that build.
bool gwUp() {
  return gwStarted && gwSocket.isConnected();
}
#endif // !B1_LAN_ONLY

// Legacy transport, kept as the auto-failover backup and the B1_LAN_ONLY build.
void sendData(float temperature, float humidity,
              int pir, int lightPercent) {
  if (WiFi.status() != WL_CONNECTED) {
    Serial.println("WiFi disconnected - data not sent");
    return;
  }

  JsonDocument doc;
  doc["temperature"] = temperature;
  doc["humidity"] = humidity;
  doc["pir"] = pir;

  doc["lux"] = lightPercent;
  // Extra key only: Board 2's validator checks the four sensor fields.
  doc["fw"] = FIRMWARE_VERSION;

  String payload;
  serializeJson(doc, payload);

  HTTPClient http;
  http.setConnectTimeout(3000);
  http.setTimeout(3000);

  if (!http.begin(serverURL)) {
    Serial.println("Cannot open server URL");
    return;
  }

  http.addHeader("Content-Type", "application/json");

  Serial.print("Sending: ");
  Serial.println(payload);

  int code = http.POST(payload);

  if (code > 0) {
    Serial.print("HTTP status: ");
    Serial.println(code);
    Serial.println(http.getString());

    if (code >= 200 && code < 300) {
      Serial.println("Data sent successfully");
    } else {
      Serial.println("Server rejected the request");
    }
  } else {
    Serial.print("POST failed: ");
    Serial.println(HTTPClient::errorToString(code));
  }

  http.end();
}

// ===== OTA: pull side =====
// Same shape as Board 2's otaTask, inline because Board 1's loop is a plain 2 s
// cadence. Two-slot safety is the library's: the image lands in the inactive
// app slot, so a failed or interrupted download leaves the old firmware booting.
void checkForUpdate() {
  if (WiFi.status() != WL_CONNECTED) {
    return;
  }

  // --- 1. what does the host say board1 should be running? ---
  WiFiClientSecure versionTls;
  versionTls.setInsecure();   // course build: no pinned CA yet
  versionTls.setHandshakeTimeout(OTA_TLS_HANDSHAKE_TIMEOUT_S);

  HTTPClient http;
  http.setConnectTimeout(OTA_CONNECT_TIMEOUT_MS);
  http.setTimeout(OTA_HTTP_TIMEOUT_MS);
  http.setReuse(false);

  if (!http.begin(versionTls,
                  String(OTA_HOST_URL) + "/version?board=" FIRMWARE_BOARD_ID)) {
    Serial.println("OTA: cannot open version URL");
    return;
  }

  int code = http.GET();
  if (code != HTTP_CODE_OK) {
    Serial.printf("OTA: version check failed (%d)\n", code);
    http.end();
    return;
  }

  JsonDocument doc;
  DeserializationError err = deserializeJson(doc, http.getString());
  http.end();   // drop this TLS session before the download opens its own

  if (err != DeserializationError::Ok) {
    Serial.println("OTA: bad version JSON");
    return;
  }

  const char* latest = doc["version"] | "";
  if (strlen(latest) == 0 || strcmp(latest, FIRMWARE_VERSION) == 0) {
    return;     // already current (or unusable answer): stay silent
  }

  // --- 2. download it into the inactive slot ---
  Serial.printf("OTA: v%s -> v%s, updating\n", FIRMWARE_VERSION, latest);

  WiFiClientSecure downloadTls;
  downloadTls.setInsecure();
  downloadTls.setHandshakeTimeout(OTA_TLS_HANDSHAKE_TIMEOUT_S);

  HTTPUpdate httpUpdate(OTA_UPDATE_TIMEOUT_MS);
  t_httpUpdate_return r = httpUpdate.update(
    downloadTls,
    String(OTA_HOST_URL) + "/firmware/" FIRMWARE_BOARD_ID ".bin",
    FIRMWARE_VERSION);      // sent as x-ESP32-version

  // HTTP_UPDATE_OK never reaches here: the board reboots into the new slot.
  if (r != HTTP_UPDATE_OK) {
    Serial.printf("OTA failed: %s\n", httpUpdate.getLastErrorString().c_str());
  }
}

// Rate limiter for checkForUpdate(). The first call fires right after the first
// telemetry send, so pressing the reset button forces an immediate check.
void maybeCheckForUpdate() {
  static unsigned long lastCheck = 0;
  static bool firstCheck = true;

  if (!firstCheck && millis() - lastCheck < OTA_CHECK_INTERVAL_MS) {
    return;
  }
  firstCheck = false;
  lastCheck = millis();

  unsigned long started = millis();
  checkForUpdate();

  // Visible only when a failed check actually held the loop up (no internet).
  unsigned long elapsed = millis() - started;
  if (elapsed > 1000) {
    Serial.printf("OTA: check took %lu ms\n", elapsed);
  }
}

void setup() {
  Serial.begin(115200);
  Serial.printf("FW %s v%s\n", FIRMWARE_BOARD_ID, FIRMWARE_VERSION);

  pinMode(PIR_PIN, INPUT);
  dht.begin();
  dhtPresent = dhtPing();
  lastDhtProbe = millis();
  Serial.printf("DHT22 on GPIO%d: %s\n", DHT_PIN,
                dhtPresent ? "responding" : "NO RESPONSE - telemetry paused");

  analogReadResolution(12);
  analogSetPinAttenuation(LIGHT_PIN, ADC_11db);

  WiFi.mode(WIFI_STA);
  WiFi.setAutoReconnect(true);
  connectWiFi();

  Serial.println("Ready");
#if B1_LAN_ONLY
  Serial.println("Transport: legacy direct POST (B1_LAN_ONLY)");
#else
  Serial.print("Transport: gateway ");
  Serial.print(GW_HOST);
  Serial.print(GW_PATH);
  Serial.println(" (legacy POST as failover)");
#endif
  Serial.println("PIR needs about 30-60 seconds to stabilize");
  Serial.println("KY-018: GPIO34 | Light level: 0-100");

  lastSendTime = millis();
}

void loop() {
#if !B1_LAN_ONLY
  gwLoop();
#endif

  if (millis() - lastSendTime < SEND_INTERVAL) {
    delay(10);
    return;
  }

  lastSendTime = millis();

  // ===== อ่าน PIR =====
  int pir = digitalRead(PIR_PIN);

  // ===== อ่าน KY-018 =====
  int rawLight = analogRead(LIGHT_PIN);

  lightLevel = map(
    rawLight,
    DARK_VALUE,
    BRIGHT_VALUE,
    0,
    100
  );
  lightLevel = constrain(lightLevel, 0, 100);

  // ===== อ่าน DHT22 =====
  // Only read a sensor the boot probe actually found; see dhtPing().
  if (!dhtPresent && millis() - lastDhtProbe >= DHT_PROBE_INTERVAL_MS) {
    lastDhtProbe = millis();
    dhtPresent = dhtPing();
    if (dhtPresent) {
      Serial.println("DHT22 detected - telemetry resumed");
    }
  }

  float temperature = NAN;
  float humidity = NAN;
  if (dhtPresent) {
    temperature = dht.readTemperature();
    humidity = dht.readHumidity();
  }

  Serial.print("PIR: ");
  Serial.println(pir ? "MOTION DETECTED" : "NO MOTION");

  Serial.print("Light level: ");
  Serial.print(lightLevel);
  Serial.print("/100 | Raw: ");
  Serial.println(rawLight);

  // A dying data line returns frames that survive isnan (the bench saw 214 C),
  // so only a plausible reading replaces the last good sample. Gating the whole
  // tick on the DHT is worse: PIR and light are still worth sending.
  const bool dhtOk = !isnan(temperature) && !isnan(humidity) &&
                     temperature > -40.0f && temperature < 80.0f &&
                     humidity >= 0.0f && humidity <= 100.0f;

  if (dhtOk) {
    lastGoodTemperature = temperature;
    lastGoodHumidity = humidity;
  } else {
    temperature = lastGoodTemperature;
    humidity = lastGoodHumidity;
    Serial.println(dhtPresent ? "DHT22 reading failed - sending last good"
                              : "DHT22 absent - sending last good");
  }

  Serial.print("Temperature: ");
  Serial.print(temperature, 1);
  Serial.print(" C | Humidity: ");
  Serial.print(humidity, 1);
  Serial.println(" %");

#if !B1_LAN_ONLY
  if (gwUp()) {
    JsonDocument doc;
    doc["type"] = "telemetry";
    doc["board"] = "board1";
    doc["temperature"] = temperature;
    doc["humidity"] = humidity;
    doc["dhtOk"] = dhtOk;          // false = values above are the last good one
    doc["pir"] = pir;
    doc["lux"] = lightLevel;  // same field names Board 2 expects
    doc["fw"] = FIRMWARE_VERSION;

    String out;
    serializeJson(doc, out);
    gwSocket.sendTXT(out);
  }
  else {
    // Gateway unreachable: same data, same fields, legacy direct POST.
    sendData(temperature, humidity, pir, lightLevel);
  }
#else
  sendData(temperature, humidity, pir, lightLevel);
#endif

  // OTA check runs AFTER the send, so a firmware download (which ends in a
  // reboot) can never swallow a telemetry tick that was already due.
  maybeCheckForUpdate();
}
