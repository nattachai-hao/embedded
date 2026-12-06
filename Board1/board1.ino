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
#include <freertos/FreeRTOS.h>
#include <freertos/semphr.h>
#include <freertos/task.h>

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

// Board 2's heap gate. The gateway socket's persistent TLS and the download's
// TLS share the heap, and two overlapping TLS sessions is exactly the
// Update.begin() malloc failure Board 2 root-caused.
const int OTA_UPDATE_ATTEMPTS = 3;
const uint32_t OTA_MIN_FREE_HEAP = 90000;
const uint32_t OTA_MIN_LARGEST_BLOCK = 30000;
const uint32_t OTA_HEAP_WAIT_MS = 12000;

// IP ของบอร์ดเพื่อนที่รับข้อมูล — legacy backup path only
const char* serverURL = "http://" BOARD2_LAN_IP "/api/sensors";

// ===== ขาเซนเซอร์ =====
#define DHT_PIN 32
#define DHT_TYPE DHT22
#define PIR_PIN 26

// Light sensor, analog output (module AO): S -> GPIO34, + -> 3V3, - -> GND.
// GPIO34 is ADC1_CH6, input-only, no internal pull — usable with Wi-Fi on.
// The module's DO comparator is ignored; we threshold the analog value
// ourselves (LIGHT_HALF_MV). Anchors measured 2026-12-06 on the bench:
// bright room ~1886 mV, covered/dark ~3165 mV — the ADC rises in the dark.
const int LIGHT_PIN = 34;
const int LIGHT_BRIGHT_MV = 1886;  // measured bright-room anchor
const int LIGHT_DARK_MV   = 3165;  // measured covered/dark anchor
// Manual comparator: more than halfway to the dark anchor = dark (1).
const int LIGHT_HALF_MV = (LIGHT_BRIGHT_MV + LIGHT_DARK_MV) / 2;

// ===== PIR edge interrupt =====
// The ISR only latches "a rising edge happened" + when. It never touches
// Serial/mutexes/heap, and plain millis() is not formally FromISR-safe, so
// the timestamp comes from xTaskGetTickCountFromISR(). The ISR can land a few
// ms late while dht.read()/dhtPing() hold interrupts off — harmless, the PIR
// module holds its output HIGH for seconds.
// (Definition sits below struct Board1Readings: Arduino's .ino prototype
// insertion puts auto-prototypes before the first function, and this would
// otherwise become the first function — ahead of the struct.)
volatile bool pirMotionPending = false;
volatile uint32_t pirMotionAtMs = 0;

// ===== Shared sensor snapshot =====
// sensorTask copies in, loop()/commTask copy out — never hold the mutex across
// DHT reads or network I/O. A mutex snapshot instead of a queue: telemetry is
// latest-value-wins (Board 2's precedent).
struct Board1Readings {
  float temperature, humidity;
  bool  dhtOk;
  int   pir;
  bool  lightOn;             // true = light detected (analog below threshold)
  int   lightMv;             // raw analog light reading, millivolts
  uint32_t seq;              // sensorTask bumps every sample, identical or not
};
Board1Readings latestReadings = {};
SemaphoreHandle_t readingsMutex;

// Last plausible DHT22 sample. The sensor on the bench reads a few frames then
// dies, so a failed read re-sends this instead of muting the whole tick.
// sensorTask-only: read/written inside readSensors().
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

void IRAM_ATTR pirIsr() {
  pirMotionAtMs = (uint32_t)xTaskGetTickCountFromISR() * portTICK_PERIOD_MS;
  pirMotionPending = true;
}

// อ่านและส่งข้อมูลทุก 2 วินาที — 2 s is also the DHT22's minimum sampling
// interval, so the sample tick and the telemetry tick share one cadence.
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

// One sensor pass — the old loop()'s read block with unchanged behaviour:
// PIR and light are always sampled, a DHT read only when present, and only a
// plausible reading replaces the last good sample. Runs only in sensorTask,
// never under the mutex.
Board1Readings readSensors() {
  Board1Readings r = {};
  r.seq = 0;                       // caller assigns seq under the mutex

  // ===== อ่าน PIR =====
  // The interrupt latches edges the 2 s sampling could miss; the reported
  // value is "level HIGH now OR an edge was latched since the last sample".
  // Clear first: an edge landing mid-consume just re-latches for next tick.
  bool motionLatched = false;
  if (pirMotionPending) {
    pirMotionPending = false;
    motionLatched = true;
    Serial.printf("PIR edge latched (t=%lu ms)\n", (unsigned long)pirMotionAtMs);
  }
  r.pir = (motionLatched || digitalRead(PIR_PIN) == HIGH) ? 1 : 0;

  // ===== อ่านแสง (analog AO, thresholded ourselves) =====
  r.lightMv = analogReadMilliVolts(LIGHT_PIN);
  bool dark = r.lightMv > LIGHT_HALF_MV;   // our own comparator: 1 = dark
  r.lightOn = !dark;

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
  Serial.println(r.pir ? "MOTION DETECTED" : "NO MOTION");

  Serial.print("Light: ");
  Serial.print(r.lightOn ? "ON" : "OFF");
  Serial.printf(" (%d mV)\n", r.lightMv);

  // A dying data line returns frames that survive isnan (the bench saw 214 C),
  // so only a plausible reading replaces the last good sample. Gating the whole
  // tick on the DHT is worse: PIR and light are still worth sending.
  r.dhtOk = !isnan(temperature) && !isnan(humidity) &&
            temperature > -40.0f && temperature < 80.0f &&
            humidity >= 0.0f && humidity <= 100.0f;

  if (r.dhtOk) {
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

  r.temperature = temperature;
  r.humidity = humidity;
  return r;
}

// The only place that touches the DHT pin and its probe state. Pinned to
// core 1: dht.read() and dhtPing() hold interrupts off, and until now that
// happened on core 1 (loopTask) — an unpinned task could land beside the WiFi
// stack on core 0.
void sensorTask(void *) {
  const TickType_t sampleInterval = pdMS_TO_TICKS(SEND_INTERVAL);
  TickType_t lastWakeTime = xTaskGetTickCount();

  for (;;) {
    Board1Readings r = readSensors();

    xSemaphoreTake(readingsMutex, portMAX_DELAY);
    r.seq = latestReadings.seq + 1;  // every sample bumps, values identical or not
    latestReadings = r;
    xSemaphoreGive(readingsMutex);

    xTaskDelayUntil(&lastWakeTime, sampleInterval);
  }
}

// ===== Primary transport: outbound WS to the gateway =====
// B1_LAN_ONLY compiles this whole block out: legacy direct POST only.
#if !B1_LAN_ONLY
WebSocketsClient gwSocket;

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

#endif // !B1_LAN_ONLY

// ===== commTask: pump the gateway socket AND send telemetry =====
// Board 2's wsTask merges pump+send in one task because WebSocketsClient must
// have a single owner — no other task may touch gwSocket/sendTXT/isConnected().
// Known residual: sendData()'s blocking POST (3 s + 3 s) runs in this task too,
// so while in failover the pump starves for the POST's duration and gateway
// recovery is detected late by up to ~POST + reconnect interval. That is the
// status quo of the old loop() (its POST already stalled gwLoop there) and
// only costs reconnect latency on a path that is already down — accepted.
void commTask(void *) {
  // Set only in the WS build; B1_LAN_ONLY compiles every use out.
  [[maybe_unused]] bool gwStarted = false;
  unsigned long lastTelemetry = 0;
  const TickType_t pumpTick = pdMS_TO_TICKS(10);

  for (;;) {
#if !B1_LAN_ONLY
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
      // Drop the socket while Wi-Fi is down; reconnect once it returns.
      gwSocket.disconnect();
      gwStarted = false;
    }
#endif

    if (millis() - lastTelemetry >= SEND_INTERVAL) {
      Board1Readings r;
      xSemaphoreTake(readingsMutex, portMAX_DELAY);
      r = latestReadings;
      xSemaphoreGive(readingsMutex);

      // seq 0 = no sensor pass yet (the first ~2 s after boot): never send the
      // struct's zero values.
      if (r.seq > 0) {
        lastTelemetry = millis();

#if !B1_LAN_ONLY
        if (WiFi.status() == WL_CONNECTED && gwStarted &&
            gwSocket.isConnected()) {
          JsonDocument doc;
          doc["type"] = "telemetry";
          doc["board"] = "board1";
          doc["temperature"] = r.temperature;
          doc["humidity"] = r.humidity;
          doc["dhtOk"] = r.dhtOk;        // false = last good values above
          doc["pir"] = r.pir;
          // lux field kept for Board 2's validator (is<float>) and the viewer:
          // the digital sensor now sends 1.0 = light ON, 0.0 = light OFF.
          doc["lux"] = r.lightOn ? 1.0f : 0.0f;
          doc["fw"] = FIRMWARE_VERSION;

          String out;
          serializeJson(doc, out);
          gwSocket.sendTXT(out);
        }
        else
#endif
        {
          // Gateway unreachable (or B1_LAN_ONLY): same data, same 4 fields as
          // always. sendData() itself reports the Wi-Fi-down case.
          sendData(r.temperature, r.humidity, r.pir, r.lightOn ? 1 : 0);
        }
      }
    }

    vTaskDelay(pumpTick);
  }
}

// Legacy transport, kept as the auto-failover backup and the B1_LAN_ONLY build.
// lightOn arrives as 0/1; the JSON keeps the "lux" key (Board 2's legacy
// endpoint validates the same four sensor fields).
void sendData(float temperature, float humidity,
              int pir, int lightOn) {
  if (WiFi.status() != WL_CONNECTED) {
    Serial.println("WiFi disconnected - data not sent");
    return;
  }

  JsonDocument doc;
  doc["temperature"] = temperature;
  doc["humidity"] = humidity;
  doc["pir"] = pir;

  doc["lux"] = lightOn;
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
// Board 2's otaTask shape: heap-gated, three download attempts, priority 0 so
// a pull never delays the sensors or the gateway pump. Two-slot safety is the
// library's: the image lands in the inactive app slot, so a failed or
// interrupted download leaves the old firmware booting.

// True once the heap can serve Update's 4 KB buffer plus the download's own
// allocations. Called in a short wait loop before starting a pull.
static bool otaHeapReady() {
  return ESP.getFreeHeap() >= OTA_MIN_FREE_HEAP &&
         ESP.getMaxAllocHeap() >= OTA_MIN_LARGEST_BLOCK;
}

// --- 1. what does the host say this board should be running? ---
// Fills latest and returns true when the manifest carries a different version.
static bool otaVersionDiffers(char *latest, size_t latestSize) {
  if (WiFi.status() != WL_CONNECTED) {
    return false;
  }

  WiFiClientSecure versionTls;
  versionTls.setInsecure();   // course build: no pinned CA yet
  versionTls.setHandshakeTimeout(OTA_TLS_HANDSHAKE_TIMEOUT_S);

  HTTPClient http;
  http.setConnectTimeout(OTA_CONNECT_TIMEOUT_MS);
  http.setTimeout(OTA_HTTP_TIMEOUT_MS);
  http.setReuse(false);

  bool differs = false;

  if (http.begin(versionTls,
                 String(OTA_HOST_URL) + "/version?board=" FIRMWARE_BOARD_ID)) {
    int code = http.GET();
    if (code == HTTP_CODE_OK) {
      JsonDocument doc;
      DeserializationError err = deserializeJson(doc, http.getString());
      if (err == DeserializationError::Ok) {
        const char* v = doc["version"] | "";
        snprintf(latest, latestSize, "%s", v);
        // An empty version is a malformed manifest, not a new build.
        if (strlen(v) > 0) {
          differs = strcmp(v, FIRMWARE_VERSION) != 0;
        }
      } else {
        Serial.println("OTA: bad version JSON");
      }
    } else if (code > 0) {
      Serial.printf("OTA: version check failed (%d)\n", code);
    }
    // code <= 0 = host unreachable: stay silent, try again next interval.
  } else {
    Serial.println("OTA: cannot open version URL");
  }

  http.end();     // drop this TLS session before the download opens its own
  versionTls.stop();
  return differs;
}

// One update check, run only from otaTask on its 250 ms poll tick.
static void otaRunCheck() {
  if (!otaHeapReady()) {
    const uint32_t waitedFrom = millis();
    Serial.printf("OTA: heap %u, largest %u - waiting\n",
                  (unsigned)ESP.getFreeHeap(),
                  (unsigned)ESP.getMaxAllocHeap());
    while (!otaHeapReady() &&
           (uint32_t)(millis() - waitedFrom) < OTA_HEAP_WAIT_MS) {
      vTaskDelay(pdMS_TO_TICKS(250));
    }
    Serial.printf("OTA: heap %u, largest %u after %u ms\n",
                  (unsigned)ESP.getFreeHeap(),
                  (unsigned)ESP.getMaxAllocHeap(),
                  (unsigned)(millis() - waitedFrom));
  }

  char latest[24] = {0};
  if (!otaVersionDiffers(latest, sizeof(latest))) {
    return;
  }

  // --- 2. download it into the inactive slot ---
  Serial.printf("OTA: v%s -> v%s, updating\n", FIRMWARE_VERSION, latest);

  for (int attempt = 1; attempt <= OTA_UPDATE_ATTEMPTS; ++attempt) {
    WiFiClientSecure downloadTls;
    downloadTls.setInsecure();
    downloadTls.setHandshakeTimeout(OTA_TLS_HANDSHAKE_TIMEOUT_S);

    HTTPUpdate httpUpdate(OTA_UPDATE_TIMEOUT_MS);
    t_httpUpdate_return result = httpUpdate.update(
      downloadTls,
      String(OTA_HOST_URL) + "/firmware/" FIRMWARE_BOARD_ID ".bin",
      FIRMWARE_VERSION);      // sent as x-ESP32-version

    // HTTP_UPDATE_OK never reaches here: the board reboots into the new slot.
    if (result != HTTP_UPDATE_FAILED) {
      break;
    }

    Serial.printf("OTA failed: %s (attempt %d/%d, heap %u, largest %u)\n",
                  httpUpdate.getLastErrorString().c_str(),
                  attempt, OTA_UPDATE_ATTEMPTS,
                  (unsigned)ESP.getFreeHeap(),
                  (unsigned)ESP.getMaxAllocHeap());

    // A failed Update.begin() has written nothing, so a retry is safe.
    if (attempt < OTA_UPDATE_ATTEMPTS) {
      vTaskDelay(pdMS_TO_TICKS(3000));
    }
  }
}

void otaTask(void *) {
  // 250 ms tick (Board 2's shape) so a due check is never more than a tick
  // late. The first check waits for seq > 0 — the first sample must exist
  // (commTask then sends it within a pump tick or two, long before this
  // task's first tick) so a download can never swallow a due telemetry send.
  // Reset-button trick: after a reboot seq>0 lands ~10 ms in and nextCheckMs
  // is still 0, so the check is immediate.
  uint32_t nextCheckMs = 0;
  bool firstSampleSeen = false;
  const TickType_t tick = pdMS_TO_TICKS(250);

  for (;;) {
    if (WiFi.status() == WL_CONNECTED) {
      if (!firstSampleSeen) {
        xSemaphoreTake(readingsMutex, portMAX_DELAY);
        firstSampleSeen = latestReadings.seq > 0;
        xSemaphoreGive(readingsMutex);
      }

      const uint32_t now = millis();
      if (firstSampleSeen && (int32_t)(now - nextCheckMs) >= 0) {
        nextCheckMs = now + (uint32_t)OTA_CHECK_INTERVAL_MS;
        otaRunCheck();

        // Board 1's bench diagnostic: a check that holds this task up >1 s
        // (no internet, unreachable host) is measurable, not guessed. Nothing
        // prints on a healthy current-version cycle.
        const uint32_t took = millis() - now;
        if (took > 1000) {
          Serial.printf("OTA: check took %lu ms\n", (unsigned long)took);
        }
      }
    }

    vTaskDelay(tick);
  }
}

void setup() {
  Serial.begin(115200);
  Serial.printf("FW %s v%s\n", FIRMWARE_BOARD_ID, FIRMWARE_VERSION);

  pinMode(PIR_PIN, INPUT);
  attachInterrupt(digitalPinToInterrupt(PIR_PIN), pirIsr, RISING);
  dht.begin();
  dhtPresent = dhtPing();
  lastDhtProbe = millis();
  Serial.printf("DHT22 on GPIO%d: %s\n", DHT_PIN,
                dhtPresent ? "responding" : "NO RESPONSE - telemetry paused");

  pinMode(LIGHT_PIN, INPUT);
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
  Serial.println("Light: GPIO34 analog AO | Light: ON/OFF (mV)");

  // Final task split: sampling in sensorTask, pump+send in commTask, OTA in
  // otaTask. sensorTask first: it publishes the seq the others gate on.
  readingsMutex = xSemaphoreCreateMutex();
  if (readingsMutex == nullptr) {
    Serial.println("Failed to create readings mutex");
    return;
  }

  // Pinned to core 1: dht.read()/dhtPing() hold interrupts off, and until now
  // that happened on core 1 (loopTask) — an unpinned task could land beside
  // the WiFi stack on core 0.
  if (xTaskCreatePinnedToCore(sensorTask, "Sensors", 4096, nullptr, 1,
                              nullptr, 1) != pdPASS) {
    Serial.println("Failed to start sensor task");
    return;
  }

  // 8 KB: the TLS handshake for the gateway socket runs in this task.
  if (xTaskCreate(commTask, "Comm", 8192, nullptr, 1, nullptr) != pdPASS) {
    Serial.println("Failed to start comm task");
  }

  // Lowest priority on purpose (0): the OTA check must never delay the sensors
  // or the gateway pump. 8 KB stack for the TLS handshakes around the download.
  if (xTaskCreate(otaTask, "OTA", 8192, nullptr, 0, nullptr) != pdPASS) {
    Serial.println("Failed to start OTA task");
  }
}

void loop() {
  // Board 2's shell: every real job lives in a task now.
  vTaskDelay(pdMS_TO_TICKS(1000));
}
