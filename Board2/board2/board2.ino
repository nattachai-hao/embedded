
#include <WiFi.h>
#include <WebServer.h>
#include <ArduinoJson.h>
#include <WebSocketsClient.h>
#include <WiFiClientSecure.h>
#include <HTTPClient.h>
#include <HTTPUpdate.h>
#include <Update.h>
#include <StreamString.h>
#include <freertos/FreeRTOS.h>
#include <freertos/semphr.h>
#include <freertos/task.h>
#include <limits.h>
#include <math.h>

// ========================================
// 1. WIFI CONFIGURATION
// ========================================
#if __has_include("WiFiSecrets.h")
#include "WiFiSecrets.h"
#else
// ใช้เครือข่าย Wi-Fi 2.4 GHz
#define WIFI_SSID "R09"
#define WIFI_PASSWORD "R3tawornm"
#endif
// ========================================
// 2. SENSOR PINS - ESP32 DEVKIT V1
// ========================================
#define MQ135_PIN 35
#define SOUND_PIN 34

// KY-037 DO (comparator threshold output) -> GPIO27.
// 33 = fan, 34/35 = input-only ADC (no pull), so 27 is one of the few normal
// pull-capable GPIOs left; it is not a strapping pin and not on the flash bus.
#define SOUND_DO_PIN 27
// Joy-IT reference: DO HIGH = mic level crosses the pot threshold. Some clones
// invert; set to 0 after a live clap/LED check if this module reads the other way.
#define SOUND_DO_ACTIVE_HIGH 1

// ========================================
// 3. MQ-135 CALIBRATION
// ========================================
// ค่าเริ่มต้นสำหรับทดลองเท่านั้น
// ต้องปรับตามค่า ADC ที่วัดได้จริงในสภาพแวดล้อมของคุณ

const int MQ_CLEAN_BASELINE = 2450;
const int MQ_POOR_LEVEL = 3500;

// ========================================
// 4. SOUND CALIBRATION
// ========================================
// เป็นค่า offset สำหรับการทดลอง
// ไม่ใช่ค่า dB SPL ที่ผ่านการสอบเทียบ
const float SOUND_CAL_OFFSET_DB = 20.0;

// ========================================
// 4B. REMOTE GATEWAY (outbound ops channel)
// ========================================
// Board 2 dials OUT to the gateway over the internet, so no board IP and no
// inbound port is ever needed on the demo-site Wi-Fi. The tunnel terminates
// TLS at Cloudflare; setInsecure() is the course build, pin the CA later.
#ifndef GW_MODE
#define GW_MODE 1        // -DGW_MODE=0 compiles the gateway channel out
#endif
#define GW_SEND_INTERVAL_MS 1000
#ifndef GW_HOST
#define GW_HOST "env-gw.siravidthongsook.net"   // override in WiFiSecrets.h
#endif
#ifndef GW_PORT
#define GW_PORT 443
#endif
#ifndef GW_PATH
#define GW_PATH "/ws/board2"
#endif

// Fan TURBO mode, the one new feature in the OTA demo. ONE source tree builds
// both images: default = v2.0.0 (no turbo, no caps), -DFAN_TURBO=1 = v2.1.0.
// The flag is the only difference, so publishing the old image is a rollback.
#ifndef FAN_TURBO
#define FAN_TURBO 0
#endif

// Shown in the viewer's Firmware row. 2.0.0 is the first OTA-capable build;
// FAN_TURBO is its minor bump, and the mode is the whole feature.
#if FAN_TURBO
#ifndef FIRMWARE_VERSION
#define FIRMWARE_VERSION "2.1.0"
#endif
#else
#ifndef FIRMWARE_VERSION
#define FIRMWARE_VERSION "2.0.0"
#endif
#endif
#ifndef FIRMWARE_BOARD_ID
#define FIRMWARE_BOARD_ID "board2"
#endif

// Advertised capabilities, feature-detected by the viewer. Tied to the same
// flag as the mode itself: a build that cannot run turbo must never claim it.
// Absent means "no extra capabilities".
#if FAN_TURBO
#ifndef GW_CAPS
#define GW_CAPS "turbo"
#endif
#endif

// ========================================
// 4C. AI FAN DECISION (remote inference)
// ========================================
// Board 2 asks the remote impulse whether the fan should run. The answer is
// only an override for AUTO mode; if the API or Wi-Fi is down the board keeps
// running the threshold logic, so the fan never depends on the internet.
#define AI_MODE          1         // 0 = compile out, threshold logic only
#define AI_URL           "https://embed-ai.siravidthongsook.net/classify"
#define AI_HEALTH_URL    "https://embed-ai.siravidthongsook.net/health"
const unsigned long AI_INTERVAL_MS = 5000;   // >= latency*10, see API doc §7
const unsigned long AI_TIMEOUT_MS  = 8000;

enum AiDecision : uint8_t { AI_OFF, AI_ON, AI_FALLBACK };

// ========================================
// 4D. OTA (pull from the OTA host, plus a manual upload route)
// ========================================
// Boards sit on the demo-site Wi-Fi, so the update host is reached through the
// Cloudflare tunnel over HTTPS. Override OTA_HOST_URL in WiFiSecrets.h when the
// hostname moves.
#ifndef OTA_HOST_URL
#define OTA_HOST_URL "https://env-ota.siravidthongsook.net"
#endif

// Stock cadence is 10 min; the demo build shortens it to 60 s. Either build
// checks as soon as Wi-Fi is up, so pressing reset forces an immediate check.
#ifdef OTA_DEMO_FAST
const unsigned long OTA_CHECK_INTERVAL_MS = 60UL * 1000UL;
#else
const unsigned long OTA_CHECK_INTERVAL_MS = 10UL * 60UL * 1000UL;
#endif

const unsigned long OTA_VERSION_TIMEOUT_MS = 8000;  // /version query only

// Update.begin() reserves one 4 KB sector buffer, and it fails (Updater.cpp
// "malloc failed") when the AI task's HTTPS call and a gateway WS reconnect
// have taken the heap. Wait for that traffic to clear, then retry: a failed
// begin() wrote nothing. Boot heap is ~296 KB, ~106 KB mid-AI-call, so the
// thresholds below are "one more TLS session still fits".
const unsigned long OTA_HEAP_WAIT_MS = 12000;
const uint32_t OTA_MIN_FREE_HEAP = 90000;
const uint32_t OTA_MIN_LARGEST_BLOCK = 30000;
const int OTA_UPDATE_ATTEMPTS = 3;

// Only one writer may touch the Update partition: otaTask sets otaPullActive
// around its download, the upload route sets otaUploadActive while receiving.
static volatile bool otaPullActive = false;
static volatile bool otaUploadActive = false;

// Set by a viewer {"op":"ota"} cmd; the poll task turns it into a check on its
// next 250 ms tick, so the check never blocks the gateway socket.
static volatile bool otaCheckRequested = false;

// ========================================
// 5. WEB SERVER
// ========================================
WebServer server(80);

// ========================================
// 5B. FAN CONTROL - F5305S MOSFET MODULE
// ========================================
// Wiring: SIG = GPIO33, GND = GND, control VCC = 3.3 V
//         12 V PSU on VIN+/VIN-, fan on OUT+/OUT-
//         1N4007/1N5819 across the fan (cathode to +12 V)
//
// GPIO high = fan on. If a meter on OUT+/OUT- reads backwards
// (inverted module variant), set FAN_INVERTED to true.
#define FAN_PIN 33
const bool FAN_INVERTED = false;

const uint32_t FAN_PWM_HZ = 1000;      // module opto + gate pull-up need ~100 us per edge
const uint8_t FAN_PWM_BITS = 8;
const uint16_t FAN_PWM_MAX = (1u << FAN_PWM_BITS) - 1;
const int FAN_MIN_PERCENT = 40;        // fan stalls below ~40 %
const uint8_t FAN_LEDC_CHANNEL = 0;    // only used on Arduino-ESP32 core 2.x

// AUTO mode thresholds (hysteresis: ON level > OFF level)
const float FAN_TEMP_ON_C = 30.0;      // temperature from Board 1
const float FAN_TEMP_OFF_C = 28.0;
const float FAN_TEMP_FULL_C = 36.0;    // 100 % at or above this
const int FAN_AIR_ON_SCORE = 40;       // MQ-135 air score (Poor < 40)
const int FAN_AIR_OFF_SCORE = 50;
const int FAN_AIR_FULL_SCORE = 10;     // 100 % at or below this

const unsigned long BOARD1_TIMEOUT_MS = 10000;

// Bench harness: serial fan commands (o/f/1/2/3/a/s/h) plus one compact
// telemetry line every 500 ms, so the fan can be tested while the sensors
// are live on the same port. Set to 0 for the quiet deployment build.
#define FAN_SERIAL_TEST 1

enum FanMode : uint8_t {
  FAN_MODE_AUTO,
  FAN_MODE_MANUAL,
  FAN_MODE_AI,
#if FAN_TURBO
  FAN_MODE_TURBO,   // 2.1.0 only; full duty, overrides like MANUAL
#endif
};

struct FanState {
  FanMode mode = FAN_MODE_AUTO;
  int manualPercent = 0;     // requested speed in MANUAL mode (0 or 40-100)
  int appliedPercent = 0;    // speed the fan task is actually outputting
  bool tempLatched = false;  // AUTO hysteresis state
  bool airLatched = false;
  AiDecision aiDecision = AI_FALLBACK;  // last AI verdict
  float aiConfidence = 0;               // cached for the dashboard
  unsigned long aiUpdatedMs = 0;        // age shown on the dashboard
};

// Stable text for logs and telemetry; unknown modes read as "auto".
const char* fanModeName(FanMode mode) {
  switch (mode) {
    case FAN_MODE_AI:
      return "ai";
    case FAN_MODE_MANUAL:
      return "manual";
#if FAN_TURBO
    case FAN_MODE_TURBO:
      return "turbo";
#endif
    case FAN_MODE_AUTO:
    default:
      return "auto";
  }
}

FanState fanState;
SemaphoreHandle_t fanMutex = nullptr;

// ========================================
// 6. SENSOR VARIABLES
// ========================================
struct LocalSensorReadings {
  int mq135Value = 0;
  int mqAirScore = 100;
  float soundRms = 0;
  float soundDb = 0;
  int soundAdcMin = 0;
  int soundAdcMax = 0;
  bool soundDetected = false;
  bool soundDoRaw = false;
};

LocalSensorReadings latestLocalReadings;
SemaphoreHandle_t localReadingsMutex = nullptr;

LocalSensorReadings readLocalSensors();

// Board 1 data is owned by the communication task.
float temperature = 0;
float humidity = 0;
int pirStatus = 0;
float lightLux = 0;

bool board1Received = false;
unsigned long lastBoard1Update = 0;

// Protects the Board 1 values above: the web task writes them,
// the fan task reads temperature for AUTO mode.
SemaphoreHandle_t board1Mutex = nullptr;

// ========================================
// 7. MQ-135 AIR QUALITY CALCULATION
// ========================================
int calculateAirQuality(int mq135Value) {

  // ค่า ADC ต่ำ = คะแนนดี
  // ค่า ADC สูง = คะแนนลดลง
  int score = map(
    mq135Value,
    MQ_CLEAN_BASELINE,
    MQ_POOR_LEVEL,
    100,
    0
  );

  return constrain(score, 0, 100);
}

// ========================================
// 8. AIR QUALITY LEVEL
// ========================================
const char* getAirQualityLevel(int mqAirScore) {

  if (mqAirScore >= 70) {
    return "Good";
  }
  else if (mqAirScore >= 40) {
    return "Moderate";
  }
  else {
    return "Poor";
  }
}

// ========================================
// 9. READ LOCAL SENSORS
// ========================================
LocalSensorReadings readLocalSensors() {

  LocalSensorReadings readings;

  // ---------- MQ-135 ----------
  long total = 0;

  for (int i = 0; i < 20; i++) {
    total += analogRead(MQ135_PIN);
    delayMicroseconds(500);
  }

  readings.mq135Value = total / 20;
  readings.mqAirScore = calculateAirQuality(readings.mq135Value);

  // ---------- KY-037 ----------
  const int sampleCount = 400;

  double sum = 0;
  double sumSquares = 0;
  int adcMin = INT_MAX;
  int adcMax = INT_MIN;

  for (int i = 0; i < sampleCount; i++) {

    int value = analogRead(SOUND_PIN);

    sum += value;
    sumSquares += (double)value * value;
    adcMin = min(adcMin, value);
    adcMax = max(adcMax, value);

    delayMicroseconds(200);
  }

  readings.soundAdcMin = adcMin;
  readings.soundAdcMax = adcMax;

  // ---------- KY-037 DO threshold ----------
  const bool doRaw = digitalRead(SOUND_DO_PIN);

  readings.soundDetected =
    SOUND_DO_ACTIVE_HIGH ? doRaw : !doRaw;
  readings.soundDoRaw = doRaw;

  // Remove DC bias
  double mean = sum / sampleCount;

  double variance =
    (sumSquares / sampleCount) - (mean * mean);

  if (variance < 0) {
    variance = 0;
  }

  readings.soundRms = sqrt(variance);

  // Estimated relative dB only
  if (readings.soundRms > 0.1) {

    readings.soundDb =
      20.0 * log10(readings.soundRms) +
      SOUND_CAL_OFFSET_DB;
  }

  return readings;
}

// ========================================
// 9B. FAN OUTPUT + AUTO LOGIC
// ========================================
void fanPwmWriteDuty(uint16_t duty) {
  if (FAN_INVERTED) {
    duty = FAN_PWM_MAX - duty;
  }
#if ESP_ARDUINO_VERSION_MAJOR >= 3
  ledcWrite(FAN_PIN, duty);
#else
  ledcWrite(FAN_LEDC_CHANNEL, duty);
#endif
}

// 0 = off, anything else is clamped to FAN_MIN_PERCENT..100.
static int clampFanPercent(int percent) {
  percent = constrain(percent, 0, 100);

  if (percent > 0 && percent < FAN_MIN_PERCENT) {
    percent = FAN_MIN_PERCENT;
  }

  return percent;
}

static uint16_t percentToDuty(int percent) {
  return (uint16_t)((percent * FAN_PWM_MAX + 50) / 100);
}

// Writes the speed to the fan and returns what was really applied.
int fanWritePercent(int percent) {
  percent = clampFanPercent(percent);
  fanPwmWriteDuty(percentToDuty(percent));
  return percent;
}

void fanPwmInit() {
  pinMode(FAN_PIN, OUTPUT);
  digitalWrite(FAN_PIN, FAN_INVERTED ? HIGH : LOW);

#if ESP_ARDUINO_VERSION_MAJOR >= 3
  ledcAttach(FAN_PIN, FAN_PWM_HZ, FAN_PWM_BITS);
#else
  ledcSetup(FAN_LEDC_CHANNEL, FAN_PWM_HZ, FAN_PWM_BITS);
  ledcAttachPin(FAN_PIN, FAN_LEDC_CHANNEL);
#endif

  fanWritePercent(0);
}

// Linear map of "how bad is it" (0..1) onto FAN_MIN_PERCENT..100
int fanSeverityToPercent(float severity) {
  severity = constrain(severity, 0.0f, 1.0f);
  return FAN_MIN_PERCENT +
         (int)(severity * (100 - FAN_MIN_PERCENT) + 0.5f);
}

// How hard the temperature alone asks for the fan, as a running percentage.
int tempSeverityPercent(float tempC) {
  return fanSeverityToPercent(
    (tempC - FAN_TEMP_ON_C) / (FAN_TEMP_FULL_C - FAN_TEMP_ON_C)
  );
}

// How hard the air score alone asks for the fan (lower score = worse air).
int airSeverityPercent(int airScore) {
  return fanSeverityToPercent(
    (float)(FAN_AIR_ON_SCORE - airScore) /
    (float)(FAN_AIR_ON_SCORE - FAN_AIR_FULL_SCORE)
  );
}

// AUTO mode: the fan follows the worse of temperature and air quality.
// Temperature is ignored while Board 1 is offline (air quality still works).
int calculateAutoPercent(FanState &state,
                         bool tempValid,
                         float tempC,
                         int airScore) {

  // ---------- AI verdict ----------
  // Only FAN_MODE_AI follows the remote verdict. AUTO keeps the local
  // thresholds, so aiTask can keep polling for a fresh answer without
  // turning plain AUTO into AI behind the user's back.
  // The model's ON is "latched": the minimum running speed applies even when
  // both severities are zero, then it escalates with the same mapping.
  if (state.mode == FAN_MODE_AI && state.aiDecision == AI_ON) {
    const int tempPercent = tempValid ? tempSeverityPercent(tempC) : 0;
    return max(tempPercent, airSeverityPercent(airScore));
  }

  // Explicit model OFF — no 40 % floor.
  if (state.mode == FAN_MODE_AI && state.aiDecision == AI_OFF) {
    return 0;
  }

  // ---------- AI_FALLBACK (or plain AUTO): threshold logic, unchanged ----------

  // ---------- Temperature ----------
  if (!tempValid) {
    state.tempLatched = false;
  }
  else if (tempC >= FAN_TEMP_ON_C) {
    state.tempLatched = true;
  }
  else if (tempC < FAN_TEMP_OFF_C) {
    state.tempLatched = false;
  }

  int tempPercent = 0;

  if (state.tempLatched) {
    tempPercent = tempSeverityPercent(tempC);
  }

  // ---------- Air quality ----------
  if (airScore < FAN_AIR_ON_SCORE) {
    state.airLatched = true;
  }
  else if (airScore >= FAN_AIR_OFF_SCORE) {
    state.airLatched = false;
  }

  int airPercent = 0;

  if (state.airLatched) {
    airPercent = airSeverityPercent(airScore);
  }

  return max(tempPercent, airPercent);
}

// ========================================
// 9C. SERIAL BENCH HARNESS
// ========================================
#if FAN_SERIAL_TEST
// The fan task stays the only code that writes PWM. This harness only edits
// fanState (MANUAL mode + speed), the same path the web endpoint uses, so the
// two can never fight over the output pin.
//
// Commands: o off | f full | 1 cold-start | 2 ramp | 3 hold 30 s
//           a auto | s status | h help
//
// Everything below is non-blocking on purpose: the original bench sketch used
// delay(), which would also freeze the sensor reporting.

enum SerialTest : uint8_t {
  TEST_IDLE,
  TEST_COLD_START,
  TEST_RAMP,
  TEST_HOLD
};

static const uint32_t RAMP_STEP_MS = 250; // matches the fan task period
static const int      RAMP_STEP_PCT = 4;
static const int      RAMP_LAST_INDEX = 50; // 0..100 then back to 0

static SerialTest sTest = TEST_IDLE;
static uint8_t    sColdCycle = 0;
static bool       sColdOn = false;
static int        sRampIndex = 0;
static uint8_t    sHoldSecond = 0;
static uint32_t   sNextEventMs = 0;
static uint32_t   sNextTelemetryMs = 0;

static void serialFanSet(int percent) {
  percent = clampFanPercent(percent);

  xSemaphoreTake(fanMutex, portMAX_DELAY);
  fanState.mode = FAN_MODE_MANUAL;
  fanState.manualPercent = percent;
  xSemaphoreGive(fanMutex);
}

static void serialFanAuto() {
  sTest = TEST_IDLE;

  xSemaphoreTake(fanMutex, portMAX_DELAY);
  fanState.mode = FAN_MODE_AUTO;
  xSemaphoreGive(fanMutex);
}

static void serialTestStop() {
  sTest = TEST_IDLE;
  serialFanSet(0);
}

// Index 0 -> 100 then 96 -> 0 in 4 % steps, mirroring the bench sketch's
// duty sweep while the 40 % floor still clamps anything below it.
static int rampPercentAt(int index) {
  if (index <= 25) {
    return index * RAMP_STEP_PCT;
  }

  return (RAMP_LAST_INDEX - index) * RAMP_STEP_PCT;
}

static void serialBoard1Line() {
  bool online;
  float t;
  float h;
  float lux;
  int pir;

  xSemaphoreTake(board1Mutex, portMAX_DELAY);
  online = board1Received &&
           (millis() - lastBoard1Update < BOARD1_TIMEOUT_MS);
  t = temperature;
  h = humidity;
  pir = pirStatus;
  lux = lightLux;
  xSemaphoreGive(board1Mutex);

  if (online) {
    Serial.printf("B1 %.1fC %.0f%%RH pir %d lux %.0f\n", t, h, pir, lux);
  }
  else {
    Serial.println(F("B1 offline"));
  }
}

// One line with both sides of the bench: what the fan is being told, and what
// every sensor currently reads. Runs while a test is active.
static void serialTelemetry() {
  LocalSensorReadings readings;

  xSemaphoreTake(localReadingsMutex, portMAX_DELAY);
  readings = latestLocalReadings;
  xSemaphoreGive(localReadingsMutex);

  FanMode mode;
  int applied;

  xSemaphoreTake(fanMutex, portMAX_DELAY);
  mode = fanState.mode;
  applied = fanState.appliedPercent;
  xSemaphoreGive(fanMutex);

  Serial.printf("[%6.1fs] fan %-6s %3d%% (duty %3u) | "
                "MQ %4d score %3d %-8s | snd rms %5.1f db %5.1f do %s | ",
                millis() / 1000.0f,
                fanModeName(mode),
                applied,
                (unsigned)percentToDuty(applied),
                readings.mq135Value,
                readings.mqAirScore,
                getAirQualityLevel(readings.mqAirScore),
                readings.soundRms,
                readings.soundDb,
                readings.soundDetected ? "HIT" : "idle");

  serialBoard1Line();
}

static void serialStatus() {
  LocalSensorReadings readings;
  FanMode mode;
  int manual;
  int applied;

  xSemaphoreTake(localReadingsMutex, portMAX_DELAY);
  readings = latestLocalReadings;
  xSemaphoreGive(localReadingsMutex);

  xSemaphoreTake(fanMutex, portMAX_DELAY);
  mode = fanState.mode;
  manual = fanState.manualPercent;
  applied = fanState.appliedPercent;
  xSemaphoreGive(fanMutex);

  Serial.printf("pin GPIO33  mode %s  output duty %u/255 (%d%%)\n",
                fanModeName(mode),
                (unsigned)percentToDuty(applied),
                applied);

  if (mode == FAN_MODE_MANUAL) {
    Serial.printf("manual request %d%%\n", manual);
  }

  Serial.printf("MQ ADC %d  score %d (%s)  sound RMS %.2f  dB %.1f  DO %s\n",
                readings.mq135Value,
                readings.mqAirScore,
                getAirQualityLevel(readings.mqAirScore),
                readings.soundRms,
                readings.soundDb,
                readings.soundDetected ? "HIT" : "idle");

  serialBoard1Line();
}

static void serialStartColdStart() {
  serialFanSet(0);

  sTest = TEST_COLD_START;
  sColdCycle = 0;
  sColdOn = false;
  sNextEventMs = millis();

  Serial.println(F("cold start: 5 x (3 s on / 3 s off) - the fan must spin up from rest"));
}

static void serialStartRamp() {
  sTest = TEST_RAMP;
  sRampIndex = 0;
  sNextEventMs = millis();

  Serial.println(F("ramp 0 -> 100 % -> 0, 40 % floor, 250 ms per step"));
}

static void serialStartHold() {
  serialFanSet(100);

  sTest = TEST_HOLD;
  sHoldSecond = 0;
  sNextEventMs = millis() + 1000;

  Serial.println(F("hold 100 % for 30 s - watch the FET temperature and fan speed"));
}

static void serialTestTick(uint32_t now) {
  if (sTest == TEST_IDLE) {
    return;
  }

  if ((int32_t)(now - sNextEventMs) < 0) {
    return;
  }

  switch (sTest) {

    case TEST_COLD_START:
      if (!sColdOn) {
        sColdCycle++;
        serialFanSet(100);
        sColdOn = true;
        Serial.printf("  cycle %u  ON\n", sColdCycle);
      }
      else {
        serialFanSet(0);
        sColdOn = false;
        Serial.printf("  cycle %u  OFF\n", sColdCycle);

        if (sColdCycle >= 5) {
          sTest = TEST_IDLE;
          Serial.println(F("cold start done - did it start every time?"));
        }
      }
      sNextEventMs = now + 3000;
      break;

    case TEST_RAMP: {
      const int percent = clampFanPercent(rampPercentAt(sRampIndex));

      serialFanSet(percent);
      Serial.printf("  duty %3u/255  (%3d %%)\n",
                    (unsigned)percentToDuty(percent),
                    percent);

      sRampIndex++;

      if (sRampIndex > RAMP_LAST_INDEX) {
        serialTestStop();
        Serial.println(F("ramp done"));
      }
      else {
        sNextEventMs = now + RAMP_STEP_MS;
      }
      break;
    }

    case TEST_HOLD:
      sHoldSecond++;
      Serial.printf("  %2u s\n", sHoldSecond);

      if (sHoldSecond >= 30) {
        serialTestStop();
        Serial.println(F("hold done"));
      }
      else {
        sNextEventMs = now + 1000;
      }
      break;

    default:
      sTest = TEST_IDLE;
      break;
  }
}

static void serialHelp() {
  Serial.println(F("Fan bench: o off | f full | 1 cold start | 2 ramp | "
                   "3 hold 30 s | a auto | s status | h help"));
  Serial.println(F("Telemetry: fan + MQ-135 + sound + Board 1, every 500 ms"));
}

static void serialCommand(char c) {
  switch (c) {

    case 'o':
      serialTestStop();
      Serial.println(F("fan: OFF (manual)"));
      break;

    case 'f':
      sTest = TEST_IDLE;
      serialFanSet(100);
      Serial.println(F("fan: 100 % (manual)"));
      break;

    case 'a':
      serialFanAuto();
      Serial.println(F("fan: AUTO"));
      break;

    case '1':
      serialStartColdStart();
      break;

    case '2':
      serialStartRamp();
      break;

    case '3':
      serialStartHold();
      break;

    case 's':
      serialStatus();
      break;

    case 'h':
      serialHelp();
      break;

    case '\r':
    case '\n':
      break;

    default:
      if (c >= 32 && c < 127) {
        Serial.printf("? '%c' - press h for help\n", c);
      }
      break;
  }
}

void serialTask(void *) {
  const TickType_t interval = pdMS_TO_TICKS(50);
  TickType_t lastWakeTime = xTaskGetTickCount();

  for (;;) {
    while (Serial.available() > 0) {
      serialCommand((char)Serial.read());
    }

    const uint32_t now = millis();

    serialTestTick(now);

    if ((int32_t)(now - sNextTelemetryMs) >= 0) {
      sNextTelemetryMs = now + 500;
      serialTelemetry();
    }

    xTaskDelayUntil(&lastWakeTime, interval);
  }
}
#endif // FAN_SERIAL_TEST

// ========================================
// 10. RECEIVE DATA FROM BOARD 1
// ========================================
// The one validator + writer for Board 1 readings. Both transports call it:
// the legacy POST route below and the gateway relay case in gwEvent. Field
// checks are the original four, so a malformed frame is dropped either way
// and `lastBoard1Update` only ever stamps a complete reading.
bool applyBoard1Telemetry(JsonDocument &doc) {

  if (
    !doc["temperature"].is<float>() ||
    !doc["humidity"].is<float>() ||
    !doc["pir"].is<int>() ||
    !doc["lux"].is<float>()
  ) {
    return false;
  }

  xSemaphoreTake(board1Mutex, portMAX_DELAY);

  temperature = doc["temperature"].as<float>();
  humidity = doc["humidity"].as<float>();
  pirStatus = doc["pir"].as<int>();
  lightLux = doc["lux"].as<float>();

  board1Received = true;
  lastBoard1Update = millis();

  xSemaphoreGive(board1Mutex);

#if !FAN_SERIAL_TEST
  Serial.printf("\n===== BOARD 1 DATA RECEIVED =====\n"
                "Temperature: %.2f\nHumidity: %.2f\nPIR: %d\nLight: %.2f\n",
                temperature, humidity, pirStatus, lightLux);
#endif

  return true;
}

void handleBoard1Data() {

  if (!server.hasArg("plain")) {

    server.send(
      400,
      "application/json",
      "{\"error\":\"No JSON data\"}"
    );

    return;
  }

  JsonDocument doc;

  DeserializationError error =
    deserializeJson(doc, server.arg("plain"));

  if (error) {

    server.send(
      400,
      "application/json",
      "{\"error\":\"Invalid JSON\"}"
    );

    return;
  }

  if (!applyBoard1Telemetry(doc)) {

    server.send(
      400,
      "application/json",
      "{\"error\":\"Missing sensor data\"}"
    );

    return;
  }

  server.send(
    200,
    "application/json",
    "{\"status\":\"received\"}"
  );
}

// ========================================
// 11. SEND DATA TO DASHBOARD
// ========================================
// One JSON snapshot for both /api/data and the gateway WS sender, so the
// on-site dashboard and the remote viewer cannot drift apart.
void buildTelemetry(JsonDocument &doc) {

  // The gateway routes on this key; without it every frame is silently dropped
  // (the WS path and the LAN dashboard share this one snapshot).
  doc["type"] = "telemetry";

  xSemaphoreTake(localReadingsMutex, portMAX_DELAY);
  const LocalSensorReadings readings = latestLocalReadings;
  xSemaphoreGive(localReadingsMutex);

  bool board1Online =
    board1Received &&
    (millis() - lastBoard1Update < BOARD1_TIMEOUT_MS);

  // Board 2
  doc["mq135"] = readings.mq135Value;
  doc["mqScore"] = readings.mqAirScore;
  doc["mqLevel"] = getAirQualityLevel(readings.mqAirScore);

  doc["soundDb"] = readings.soundDb;
  doc["soundRms"] = readings.soundRms;
  doc["soundDetected"] = readings.soundDetected;

  // Fan
  xSemaphoreTake(fanMutex, portMAX_DELAY);
  const FanState fan = fanState;
  xSemaphoreGive(fanMutex);

  doc["fanMode"] = fanModeName(fan.mode);
  doc["fanPercent"] = fan.appliedPercent;
  doc["aiDecision"] = fan.aiDecision == AI_ON    ? "on"
                    : fan.aiDecision == AI_OFF   ? "off"
                                                 : "fallback";
  doc["aiConfidence"] = fan.aiConfidence;
  doc["aiAgeS"] = fan.aiUpdatedMs == 0
                    ? -1
                    : (int)((millis() - fan.aiUpdatedMs) / 1000);

  // Board 1 status
  doc["board1Online"] = board1Online;

  if (board1Online) {

    doc["temperature"] = temperature;
    doc["humidity"] = humidity;
    doc["pir"] = pirStatus;
    doc["lux"] = lightLux;

  } else {

    doc["temperature"] = nullptr;
    doc["humidity"] = nullptr;
    doc["pir"] = nullptr;
    doc["lux"] = nullptr;
  }

  // Remote metadata. Additive: the LAN dashboard ignores fields it does not use.
  doc["board"] = FIRMWARE_BOARD_ID;
  doc["fw"] = FIRMWARE_VERSION;

#ifdef GW_CAPS
  doc["caps"] = GW_CAPS;
#endif
}

void handleDashboardData() {

  JsonDocument doc;

  buildTelemetry(doc);

  String output;

  serializeJson(doc, output);

  server.send(
    200,
    "application/json",
    output
  );
}

// ========================================
// 11B. FAN CONTROL ENDPOINT
// ========================================
// POST /api/fan   {"mode":"auto"}
//                 {"mode":"manual"}
//                 {"speed":0..100}   (sets MANUAL mode; 0 = off)
//                 {"mode":"manual","speed":70}
void handleFanControl() {

  if (!server.hasArg("plain")) {

    server.send(
      400,
      "application/json",
      "{\"error\":\"No JSON data\"}"
    );

    return;
  }

  JsonDocument doc;

  DeserializationError error =
    deserializeJson(doc, server.arg("plain"));

  if (error) {

    server.send(
      400,
      "application/json",
      "{\"error\":\"Invalid JSON\"}"
    );

    return;
  }

  // ---------- Mode ----------
  bool hasMode = false;
  FanMode newMode = FAN_MODE_AUTO;

  if (!doc["mode"].isNull()) {

    const char *modeText =
      doc["mode"].is<const char *>() ? doc["mode"].as<const char *>() : "";

    if (strcmp(modeText, "auto") == 0) {
      newMode = FAN_MODE_AUTO;
    }
    else if (strcmp(modeText, "manual") == 0) {
      newMode = FAN_MODE_MANUAL;
    }
#if AI_MODE
    else if (strcmp(modeText, "ai") == 0) {
      newMode = FAN_MODE_AI;
    }
#endif
    else {

      server.send(
        400,
        "application/json",
#if AI_MODE
        "{\"error\":\"mode must be auto, ai or manual\"}"
#else
        "{\"error\":\"mode must be auto or manual\"}"
#endif
      );

      return;
    }

    hasMode = true;
  }

  // ---------- Speed ----------
  bool hasSpeed = false;
  int speed = 0;

  if (!doc["speed"].isNull()) {

    if (!doc["speed"].is<int>()) {

      server.send(
        400,
        "application/json",
        "{\"error\":\"speed must be 0-100\"}"
      );

      return;
    }

    speed = clampFanPercent(doc["speed"].as<int>());

    hasSpeed = true;
  }

  if (!hasMode && !hasSpeed) {

    server.send(
      400,
      "application/json",
      "{\"error\":\"Nothing to change\"}"
    );

    return;
  }

  xSemaphoreTake(fanMutex, portMAX_DELAY);

  if (hasSpeed) {
    fanState.manualPercent = speed;

    // Setting a speed on its own means "I want to drive it by hand"
    fanState.mode = hasMode ? newMode : FAN_MODE_MANUAL;
  }
  else {
    fanState.mode = newMode;
  }

  const FanMode appliedMode = fanState.mode;
  const int manualPercent = fanState.manualPercent;

  xSemaphoreGive(fanMutex);

  Serial.printf("Fan command: mode=%s manual=%d%%\n",
                fanModeName(appliedMode),
                manualPercent);

  server.send(
    200,
    "application/json",
    "{\"status\":\"ok\"}"
  );
}

// ========================================
// 11C. FIRMWARE VERSION + MANUAL OTA UPLOAD
// ========================================
// GET /api/version — what the board says it is running. The pull path compares
// the OTA host's answer against this same FIRMWARE_VERSION.
void handleVersionInfo() {

  JsonDocument doc;

  doc["board"] = FIRMWARE_BOARD_ID;
  doc["version"] = FIRMWARE_VERSION;

  String output;

  serializeJson(doc, output);

  server.send(
    200,
    "application/json",
    output
  );
}

// One POST /api/update spans many upload callbacks (one per body chunk) and
// one final request handler, so the state of the attempt lives here.
static bool otaUploadStarted = false;
static bool otaUploadDone = false;
static const char *otaUploadError = nullptr;

// POST /api/update?board=board2 — chunk sink for a dashboard .bin upload.
// Deliberately on-site-LAN-only: the site Wi-Fi is the trusted boundary and
// remote flashing goes through the OTA host, so there is no token here.
void handleOtaUpload() {

  HTTPUpload &upload = server.upload();

  if (upload.status == UPLOAD_FILE_START) {

    otaUploadStarted = false;
    otaUploadDone = false;
    otaUploadError = nullptr;

    // Defence in depth with the host-side manifest: a .bin may only be written
    // to the board it was built for.
    if (!server.hasArg("board") || server.arg("board") != FIRMWARE_BOARD_ID) {
      otaUploadError = "wrong board";
    }
    else if (otaPullActive) {
      otaUploadError = "pull update running";
    }
    else if (!Update.begin(UPDATE_SIZE_UNKNOWN)) {
      otaUploadError = "flash begin failed";
      Update.printError(Serial);
    }

    if (otaUploadError != nullptr) {
      Serial.printf("OTA upload rejected: %s\n", otaUploadError);
      return;
    }

    otaUploadStarted = true;
    otaUploadActive = true;
    Serial.printf("OTA upload: %s (%u bytes)\n",
                  upload.filename.c_str(), (unsigned)upload.totalSize);
    return;
  }

  if (upload.status == UPLOAD_FILE_WRITE) {

    if (!otaUploadStarted || otaUploadError != nullptr) {
      return;
    }

    if (Update.write(upload.buf, upload.currentSize) != upload.currentSize) {
      otaUploadError = "flash write failed";
      Update.printError(Serial);
      Update.abort();
    }
    return;
  }

  // UPLOAD_FILE_END or UPLOAD_FILE_ABORTED: no more chunks either way.
  otaUploadActive = false;

  if (!otaUploadStarted) {
    return;
  }

  if (upload.status == UPLOAD_FILE_ABORTED) {
    if (otaUploadError == nullptr) {
      otaUploadError = "upload aborted";
    }
    Update.abort();
    return;
  }

  if (otaUploadError != nullptr) {
    return;                       // already aborted; nothing to commit
  }

  if (Update.end(true)) {         // true = commit and boot the new slot
    otaUploadDone = true;
    Serial.printf("OTA upload ok: %u bytes\n", (unsigned)upload.totalSize);
  }
  else {
    otaUploadError = "flash verification failed";
    Update.printError(Serial);
  }
}

// Runs once the whole body is consumed. Only a committed image reboots the
// board; every failure leaves the running firmware exactly as it was.
void handleOtaPost() {

  if (otaUploadDone) {

    server.send(
      200,
      "application/json",
      "{\"status\":\"rebooting\"}"
    );

    Serial.println(F("OTA: rebooting into the new firmware"));

    delay(500);                   // let the reply leave the socket
    ESP.restart();
    return;
  }

  const char *error = otaUploadError != nullptr
                        ? otaUploadError
                        : "incomplete upload";

  char body[96];

  snprintf(body, sizeof(body), "{\"error\":\"%s\"}", error);

  server.send(400, "application/json", body);

  Serial.printf("OTA upload failed: %s\n", error);
}

// ========================================
// 12. DASHBOARD HTML
// ========================================
const char webpage[] PROGMEM = R"rawliteral(
<!DOCTYPE html>
<html lang="en">

<head>
<meta charset="UTF-8">

<meta name="viewport"
content="width=device-width, initial-scale=1">

<title>IoT Environmental Monitor</title>

<style>

:root {
  --bg: #0b1120;
  --panel: #151f32;
  --panel2: #1b2940;
  --text: #edf4ff;
  --muted: #91a2bb;
  --blue: #60a5fa;
  --cyan: #22d3ee;
  --green: #34d399;
  --orange: #fb923c;
  --red: #fb7185;
  --border: rgba(255,255,255,.08);
}

* {
  box-sizing: border-box;
}

body {
  margin: 0;
  padding: 28px;
  font-family: Arial, Helvetica, sans-serif;
  color: var(--text);

  background:
    radial-gradient(
      circle at 10% 0%,
      #172b4a 0,
      transparent 35%
    ),
    radial-gradient(
      circle at 100% 0%,
      #102d3d 0,
      transparent 30%
    ),
    var(--bg);
}

.container {
  max-width: 1400px;
  margin: auto;
}

header {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 20px;
  flex-wrap: wrap;
  margin-bottom: 28px;
}

.brand {
  display: flex;
  align-items: center;
  gap: 14px;
}

.logo {
  width: 48px;
  height: 48px;
  display: grid;
  place-items: center;
  border-radius: 15px;
  font-size: 24px;
  background: linear-gradient(135deg,#2563eb,#06b6d4);
}

h1 {
  font-size: clamp(22px,4vw,30px);
  margin: 0 0 6px;
}

.subtitle {
  color: var(--muted);
  font-size: 13px;
}

.status-wrap {
  display: flex;
  gap: 10px;
  flex-wrap: wrap;
}

.status {
  padding: 10px 14px;
  border: 1px solid var(--border);
  border-radius: 30px;
  background: var(--panel);
  font-size: 13px;
  color: var(--muted);
}

.dot {
  display: inline-block;
  width: 8px;
  height: 8px;
  border-radius: 50%;
  margin-right: 7px;
  background: var(--orange);
}

.dot.online {
  background: var(--green);
  box-shadow: 0 0 10px var(--green);
}

.section-title {
  color: #c7d7ed;
  font-size: 14px;
  font-weight: bold;
  letter-spacing: 1px;
  margin: 26px 0 14px;
  text-transform: uppercase;
}

.grid {
  display: grid;
  grid-template-columns: repeat(3,minmax(0,1fr));
  gap: 16px;
}

.card {
  position: relative;
  overflow: hidden;
  padding: 21px;
  min-height: 175px;
  border: 1px solid var(--border);
  border-radius: 19px;

  background:
    linear-gradient(145deg,var(--panel2),var(--panel));

  box-shadow: 0 12px 30px rgba(0,0,0,.15);
}

.card::after {
  content: "";
  position: absolute;
  width: 110px;
  height: 110px;
  border-radius: 50%;
  right: -45px;
  top: -48px;
  background: var(--glow,rgba(96,165,250,.10));
}

.card-top {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
}

.card-title {
  font-size: 14px;
  font-weight: bold;
  color: #c6d7ef;
}

.icon {
  font-size: 22px;
}

.value {
  font-size: clamp(30px,4vw,39px);
  font-weight: 800;
  letter-spacing: -1px;
  margin-top: 22px;
  line-height: 1.1;
  overflow-wrap: anywhere;
}

.unit {
  color: var(--muted);
  font-size: 13px;
  margin-top: 7px;
}

.meter {
  height: 7px;
  margin-top: 17px;
  background: #0b1425;
  border-radius: 20px;
  overflow: hidden;
}

.meter-fill {
  height: 100%;
  width: 0%;
  border-radius: 20px;
  transition: width .4s ease;
  background: linear-gradient(90deg,var(--blue),var(--cyan));
}

.blue { --glow: rgba(96,165,250,.14); }
.cyan { --glow: rgba(34,211,238,.14); }
.green { --glow: rgba(52,211,153,.13); }
.orange { --glow: rgba(251,146,60,.13); }
.pink { --glow: rgba(251,113,133,.13); }
.purple { --glow: rgba(167,139,250,.13); }

.blue .value { color: var(--blue); }
.cyan .value { color: var(--cyan); }
.green .value { color: var(--green); }
.orange .value { color: var(--orange); }
.pink .value { color: var(--red); }
.purple .value { color: #c4b5fd; }

#mqLevel {
  margin-top: 12px;
  font-weight: bold;
  font-size: 15px;
}

#aiBadge {
  display: none;
  margin-top: 14px;
  padding: 7px 11px;
  border: 1px solid rgba(251,146,60,.45);
  border-radius: 10px;
  background: rgba(251,146,60,.14);
  color: #fbbf24;
  font-size: 12px;
  font-weight: bold;
}

#aiBadge.show {
  display: inline-block;
}

.bottom-grid {
  display: grid;
  grid-template-columns: 1.5fr 1fr;
  gap: 16px;
  margin-top: 18px;
}

.panel {
  padding: 22px;
  border: 1px solid var(--border);
  border-radius: 19px;
  background: var(--panel);
}

.panel h2 {
  font-size: 16px;
  margin: 0 0 18px;
}

#chart {
  width: 100%;
  height: 180px;
  display: block;
}

.info-row {
  display: flex;
  justify-content: space-between;
  padding: 13px 0;
  border-bottom: 1px solid var(--border);
  color: var(--muted);
  font-size: 14px;
}

.info-row:last-child {
  border-bottom: 0;
}

.info-row strong {
  color: var(--text);
}

.footer {
  text-align: center;
  color: #71839e;
  font-size: 12px;
  margin: 25px 0 5px;
  line-height: 1.8;
}

/* ---------- Fan control ---------- */

.fan-top {
  display: flex;
  justify-content: space-between;
  align-items: flex-start;
  gap: 16px;
  flex-wrap: wrap;
}

.fan-modes,
.fan-controls {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
}

.fan-controls {
  margin-top: 20px;
}

.btn {
  padding: 9px 16px;
  border: 1px solid var(--border);
  border-radius: 12px;
  background: var(--panel2);
  color: var(--muted);
  font-size: 13px;
  font-weight: bold;
  cursor: pointer;
}

.btn:hover {
  color: var(--text);
}

.btn.active {
  color: #06121f;
  background: linear-gradient(135deg,var(--blue),var(--cyan));
  border-color: transparent;
}

#fanSlider {
  flex: 1;
  min-width: 160px;
  accent-color: var(--cyan);
}

#fanSliderLabel {
  min-width: 48px;
  text-align: right;
  font-weight: bold;
}

/* ---------- Firmware upload ---------- */

.ota-row {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
}

.ota-row input[type=file] {
  flex: 1;
  min-width: 180px;
  color: var(--muted);
  font-size: 13px;
}

.btn:disabled {
  opacity: .5;
  cursor: default;
}

#otaStatus {
  margin-top: 16px;
  font-size: 13px;
  color: var(--muted);
  min-height: 18px;
}

@media(max-width:900px) {
  .grid {
    grid-template-columns: repeat(2,minmax(0,1fr));
  }

  .bottom-grid {
    grid-template-columns: 1fr;
  }
}

@media(max-width:520px) {
  body {
    padding: 17px;
  }

  .grid {
    grid-template-columns: 1fr;
  }

  .card {
    min-height: 155px;
  }
}

</style>
</head>

<body>

<div class="container">

<header>

  <div class="brand">

    <div class="logo">⌁</div>

    <div>
      <h1>IoT Environmental Monitor</h1>

      <div class="subtitle">
        Real-time environmental monitoring system
      </div>
    </div>

  </div>

  <div class="status-wrap">

    <div class="status">
      <span class="dot" id="board1Dot"></span>
      <span id="board1Status">Board 1 Connecting</span>
    </div>

    <div class="status">
      <span class="dot online"></span>
      Board 2 Online
    </div>

  </div>

</header>

<div class="section-title">
  Board 2 · Local Sensors
</div>

<div class="grid">

  <!-- MQ135 -->

  <div class="card blue">

    <div class="card-top">

      <div class="card-title">
        MQ-135 Air Quality
      </div>

      <div class="icon">🌿</div>

    </div>

    <div class="value" id="mq">
      --
    </div>

    <div class="unit">
      Air Quality Score / 100
    </div>

    <div id="mqLevel">
      Waiting...
    </div>

    <div class="meter">
      <div class="meter-fill" id="mqBar"></div>
    </div>

    <div class="unit">
      Relative sensor score · Not certified AQI
    </div>

  </div>

  <!-- SOUND -->

  <div class="card cyan">

    <div class="card-top">

      <div class="card-title">
        KY-037 Sound Level
      </div>

      <div class="icon">🔊</div>

    </div>

    <div class="value" id="sound">
      --
    </div>

    <div class="unit" id="soundDo">
      Estimated relative dB · Calibration required
    </div>

    <div class="meter">
      <div class="meter-fill" id="soundBar"></div>
    </div>

  </div>

  <!-- TEMPERATURE -->

  <div class="card green">

    <div class="card-top">

      <div class="card-title">
        Temperature
      </div>

      <div class="icon">🌡️</div>

    </div>

    <div class="value" id="temp">
      --
    </div>

    <div class="unit">
      Degrees Celsius · °C
    </div>

  </div>

  <!-- HUMIDITY -->

  <div class="card purple">

    <div class="card-top">

      <div class="card-title">
        Humidity
      </div>

      <div class="icon">💧</div>

    </div>

    <div class="value" id="humidity">
      --
    </div>

    <div class="unit">
      Relative humidity · %
    </div>

  </div>

  <!-- PIR -->

  <div class="card pink">

    <div class="card-top">

      <div class="card-title">
        PIR Motion
      </div>

      <div class="icon">🚶</div>

    </div>

    <div class="value" id="pir">
      --
    </div>

    <div class="unit">
      Motion detection status
    </div>

  </div>

  <!-- LIGHT -->

  <div class="card orange">

    <div class="card-top">

      <div class="card-title">
        Light Intensity
      </div>

      <div class="icon">☀️</div>

    </div>

    <div class="value" id="lux">
      --
    </div>

    <div class="unit">
      Illuminance · Lux
    </div>

  </div>

</div>

<div class="section-title">
  Board 2 · Fan Control
</div>

<div class="panel">

  <div class="fan-top">

    <div>

      <div class="card-title">
        🌀 Fan
      </div>

      <div class="value" id="fanValue" style="color:var(--cyan)">
        --
      </div>

      <div class="unit" id="fanDetail">
        Waiting...
      </div>

    </div>

    <div class="fan-modes">

      <button class="btn" id="btnAuto"
        onclick="setFan({mode:'auto'})">AUTO</button>

      <button class="btn" id="btnAi"
        onclick="setFan({mode:'ai'})">AI</button>

      <button class="btn" id="btnManual"
        onclick="setFan({mode:'manual'})">MANUAL</button>

    </div>

  </div>

  <div id="aiBadge">
    AI offline — threshold mode
  </div>

  <div class="meter">
    <div class="meter-fill" id="fanBar"></div>
  </div>

  <div class="fan-controls">

    <button class="btn"
      onclick="setFan({speed:0})">OFF</button>

    <input type="range" id="fanSlider"
      min="0" max="100" step="5" value="0">

    <span id="fanSliderLabel">0%</span>

    <button class="btn"
      onclick="setFan({speed:100})">FULL</button>

  </div>

  <div class="unit" style="margin-top:14px">
    AUTO follows temperature (Board 1) and air quality ·
    AI asks the remote classifier ·
    Moving the slider switches to MANUAL ·
    Minimum running speed is 40 %
  </div>

</div>

<div class="section-title">
  Board 2 · Firmware
</div>

<div class="panel">

  <h2>Over-the-air update</h2>

  <div class="ota-row">

    <input type="file" id="otaFile" accept=".bin">

    <button class="btn" id="otaUpload"
      onclick="uploadFirmware()">Upload</button>

  </div>

  <div id="otaStatus">
    Pick a board2 .bin, or let the board pull the new build itself
  </div>

  <div class="unit" style="margin-top:10px">
    The board writes the inactive slot and reboots into it; a failed or cut
    upload leaves the running firmware untouched. Do not power off during an
    upload.
  </div>

</div>

<div class="section-title">
  Monitoring Overview
</div>

<div class="bottom-grid">

  <div class="panel">

    <h2>Live Air Quality History</h2>

    <canvas id="chart"></canvas>

    <div class="unit">
      MQ-135 Air Quality Score · Recent updates
    </div>

  </div>

  <div class="panel">

    <h2>System Information</h2>

    <div class="info-row">
      <span>Board 1</span>
      <strong id="infoBoard1">Waiting</strong>
    </div>

    <div class="info-row">
      <span>Board 2</span>
      <strong style="color:#34d399">Online</strong>
    </div>

    <div class="info-row">
      <span>Firmware</span>
      <strong id="infoFirmware">--</strong>
    </div>

    <div class="info-row">
      <span>Refresh interval</span>
      <strong>0.5 seconds</strong>
    </div>

    <div class="info-row">
      <span>Last update</span>
      <strong id="lastUpdate">--</strong>
    </div>

  </div>

</div>

<div class="footer">

  ESP32 DevKit V1 · Board 2

  <br>

  IoT Environmental Monitoring System

</div>

</div>

<script>

const historyData = [];

const maxPoints = 40;

// =================================
// FAN CONTROL
// =================================

const FAN_MIN = 40;

let fanDragging = false;

let fanBusyUntil = 0;

async function setFan(payload) {

  fanBusyUntil = Date.now() + 1500;

  try {

    const response = await fetch('/api/fan', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify(payload)
    });

    if(!response.ok) {
      throw new Error('HTTP error');
    }

  }
  catch(error) {

    setText('fanDetail','Fan command failed');

  }

}

const fanSlider = document.getElementById('fanSlider');

fanSlider.addEventListener('pointerdown',()=>{
  fanDragging = true;
});

fanSlider.addEventListener('input',()=>{

  fanDragging = true;

  let v = Number(fanSlider.value);

  if(v > 0 && v < FAN_MIN) {
    v = FAN_MIN;
    fanSlider.value = v;
  }

  setText('fanSliderLabel',v + '%');

});

fanSlider.addEventListener('change',()=>{

  fanDragging = false;

  setFan({speed: Number(fanSlider.value)});

});

window.addEventListener('pointerup',()=>{
  fanDragging = false;
});

function setText(id,value) {

  document.getElementById(id).textContent = value;

}

// =================================
// FIRMWARE UPLOAD
// =================================

const otaFile = document.getElementById('otaFile');

const otaBtn = document.getElementById('otaUpload');

function otaStatus(text,color) {

  const el = document.getElementById('otaStatus');

  el.textContent = text;

  el.style.color = color || '';

}

// The board cannot report its own upload progress (flash writes stall the HTTP
// loop), so the honest UI is browser-side state, then the version answering
// again after the reboot.
async function uploadFirmware() {

  const file = otaFile.files[0];

  if(!file) {

    otaStatus('Pick a .bin file first','#fbbf24');

    return;

  }

  otaBtn.disabled = true;

  otaStatus('Uploading… do not power off','#fbbf24');

  const form = new FormData();

  form.append('firmware',file,file.name);

  try {

    // WebServer only routes multipart bodies to the upload callback, so the
    // file goes in a form field. ?board=board2 is the on-board board-id guard.
    const response = await fetch('/api/update?board=board2', {
      method: 'POST',
      body: form
    });

    if(!response.ok) {

      throw new Error('HTTP ' + response.status);

    }

    otaStatus('Rebooting… waiting for the new firmware','#22d3ee');

    waitForReboot();

  }
  catch(error) {

    otaBtn.disabled = false;

    otaStatus('Upload failed — the old firmware is still running','#fb7185');

  }

}

async function waitForReboot() {

  const before = document.getElementById('infoFirmware').textContent;

  let sawDown = false;

  for(let i = 0; i < 60; i++) {

    await new Promise(resolve=>setTimeout(resolve,1000));

    try {

      const response = await fetch('/api/version',{cache:'no-store'});

      if(!response.ok) {

        sawDown = true;

        continue;

      }

      const data = await response.json();

      const now = data.board + ' v' + data.version;

      if(sawDown || now !== before) {

        otaStatus('Running ' + now,'#34d399');

        otaBtn.disabled = false;

        otaFile.value = '';

        return;

      }

    }
    catch(error) {

      sawDown = true;

    }

  }

  otaStatus('No answer after reboot — check the board','#fb7185');

  otaBtn.disabled = false;

}

// =================================
// DRAW AIR QUALITY CHART
// =================================

function drawChart() {

  const canvas = document.getElementById('chart');

  const rect = canvas.getBoundingClientRect();

  const dpr = window.devicePixelRatio || 1;

  canvas.width = rect.width * dpr;

  canvas.height = 180 * dpr;

  const ctx = canvas.getContext('2d');

  ctx.scale(dpr,dpr);

  const w = rect.width;

  const h = 180;

  const pad = 12;

  ctx.clearRect(0,0,w,h);

  // Grid

  ctx.strokeStyle = 'rgba(255,255,255,.08)';

  ctx.lineWidth = 1;

  for(let i=0;i<4;i++) {

    const y = pad + i*(h-pad*2)/3;

    ctx.beginPath();

    ctx.moveTo(pad,y);

    ctx.lineTo(w-pad,y);

    ctx.stroke();

  }

  if(historyData.length < 2) return;

  const points = historyData.map((value,index)=>({

    x: pad + index*(w-pad*2)/(maxPoints-1),

    y: h-pad-(value/100)*(h-pad*2)

  }));

  ctx.beginPath();

  points.forEach((p,i)=>{

    if(i===0) {
      ctx.moveTo(p.x,p.y);
    } else {
      ctx.lineTo(p.x,p.y);
    }

  });

  ctx.strokeStyle = '#22d3ee';

  ctx.lineWidth = 2.5;

  ctx.stroke();

  const last = points[points.length-1];

  ctx.beginPath();

  ctx.arc(last.x,last.y,4,0,Math.PI*2);

  ctx.fillStyle = '#22d3ee';

  ctx.fill();

}

// =================================
// UPDATE DASHBOARD
// =================================

async function updateDashboard() {

  try {

    const response = await fetch(
      '/api/data',
      {cache:'no-store'}
    );

    if(!response.ok) {
      throw new Error('HTTP error');
    }

    const data = await response.json();

    // ---------- MQ135 ----------

    const score = Number(data.mqScore);

    setText('mq',score + '/100');

    const mqBar = document.getElementById('mqBar');

    mqBar.style.width =
      Math.max(0,Math.min(100,score)) + '%';

    const mqLevel = document.getElementById('mqLevel');

    if(data.mqLevel === 'Good') {

      mqLevel.style.color = '#34d399';

      mqLevel.textContent = '● GOOD';

    }
    else if(data.mqLevel === 'Moderate') {

      mqLevel.style.color = '#fbbf24';

      mqLevel.textContent = '● MODERATE';

    }
    else {

      mqLevel.style.color = '#fb7185';

      mqLevel.textContent = '● POOR';

    }

    // ---------- SOUND ----------

    const sound = Number(data.soundDb);

    setText('sound',sound.toFixed(1) + ' dB');

    setText('soundDo',data.soundDetected ? '● Above DO threshold' : 'Estimated relative dB · Calibration required');

    document.getElementById('soundBar').style.width =
      Math.min(100,Math.max(0,sound/120*100)) + '%';

    // ---------- FAN ----------

    const fanPct = Number(data.fanPercent);

    const fanAuto = data.fanMode === 'auto';

    const fanAi = data.fanMode === 'ai';

    setText('fanValue', fanPct > 0 ? fanPct + ' %' : 'OFF');

    if(fanAi) {

      const verdict = data.aiDecision === 'on' ? 'FAN_ON'
                    : data.aiDecision === 'off' ? 'FAN_OFF'
                    : 'fallback';

      const conf = Number(data.aiConfidence) * 100;

      const age = Number(data.aiAgeS);

      setText(
        'fanDetail',
        'AI · ' + verdict +
        (data.aiDecision === 'fallback' ? '' : ' · ' + conf.toFixed(1) + ' %') +
        (age >= 0 ? ' · ' + age + ' s ago' : '')
      );

    }
    else {

      setText(
        'fanDetail',
        (fanAuto ? 'Auto mode' : 'Manual mode') +
        (fanPct > 0 ? ' · running' : ' · idle')
      );

    }

    document.getElementById('aiBadge')
      .classList.toggle('show', fanAi && data.aiDecision === 'fallback');

    document.getElementById('fanBar').style.width = fanPct + '%';

    document.getElementById('btnAuto')
      .classList.toggle('active', fanAuto);

    document.getElementById('btnAi')
      .classList.toggle('active', fanAi);

    document.getElementById('btnManual')
      .classList.toggle('active', data.fanMode === 'manual');

    if(!fanDragging && Date.now() > fanBusyUntil) {

      fanSlider.value = fanPct;

      setText('fanSliderLabel', fanPct + '%');

    }

    // ---------- BOARD 1 ----------

    if(data.board1Online) {

      setText('temp',
        Number(data.temperature).toFixed(1) + ' °C'
      );

      setText('humidity',
        Number(data.humidity).toFixed(1) + ' %'
      );

      setText('pir',
        data.pir ? 'DETECTED' : 'CLEAR'
      );

      setText('lux',
        Number(data.lux).toFixed(1)
      );

      setText('board1Status','Board 1 Connected');

      setText('infoBoard1','Connected');

      document
        .getElementById('board1Dot')
        .classList.add('online');

    }
    else {

      setText('temp','--');

      setText('humidity','--');

      setText('pir','--');

      setText('lux','--');

      setText('board1Status','Board 1 Waiting');

      setText('infoBoard1','Waiting');

      document
        .getElementById('board1Dot')
        .classList.remove('online');

    }

    // ---------- HISTORY ----------

    historyData.push(score);

    if(historyData.length > maxPoints) {
      historyData.shift();
    }

    drawChart();

    // ---------- TIME ----------

    setText(
      'lastUpdate',
      new Date().toLocaleTimeString()
    );

    // ---------- FIRMWARE ----------

    setText(
      'infoFirmware',
      (data.board || 'board2') + ' v' + (data.fw || '?')
    );

  }

  catch(error) {

    setText('board1Status','Dashboard Error');

    setText('infoBoard1','Connection error');

    document
      .getElementById('board1Dot')
      .classList.remove('online');

  }

}

window.addEventListener('resize',drawChart);

setInterval(updateDashboard,500);

updateDashboard();

</script>

</body>
</html>
)rawliteral";

// ========================================
// 13. COMMUNICATION TASK
// ========================================
void communicationTask(void *) {

  // Dashboard route

  server.on("/",HTTP_GET,[]() {

    server.send_P(
      200,
      "text/html",
      webpage
    );

  });

  // API route

  server.on(
    "/api/data",
    HTTP_GET,
    handleDashboardData
  );

  // Receive Board 1

  server.on(
    "/api/sensors",
    HTTP_POST,
    handleBoard1Data
  );

  // Fan control

  server.on(
    "/api/fan",
    HTTP_POST,
    handleFanControl
  );

  // Firmware version + manual upload (on-site LAN only)

  server.on(
    "/api/version",
    HTTP_GET,
    handleVersionInfo
  );

  server.on(
    "/api/update",
    HTTP_POST,
    handleOtaPost,
    handleOtaUpload
  );

  WiFi.mode(WIFI_STA);
  WiFi.setAutoReconnect(true);
  WiFi.begin(WIFI_SSID, WIFI_PASSWORD);
#ifdef WIFI_DNS
  {  // hotspot/carrier DNS can serve stale NXDOMAIN for new domains — override it
    IPAddress dnsIp;
    if (dnsIp.fromString(WIFI_DNS)) WiFi.config(INADDR_NONE, INADDR_NONE, INADDR_NONE, dnsIp);
  }
#endif
  Serial.println("Connecting WiFi...");

  const unsigned long reconnectIntervalMs = 10000;
  unsigned long lastReconnectAttempt = millis();
  bool serverRunning = false;

  for (;;) {
    if (WiFi.status() == WL_CONNECTED) {
      if (!serverRunning) {
        server.begin();
        serverRunning = true;
        Serial.printf("WiFi Connected!\nWeb Server Started!\nOpen: http://%s\n",
                      WiFi.localIP().toString().c_str());
      }
      server.handleClient();
    } else {
      if (serverRunning) {
        server.stop();
        serverRunning = false;
        Serial.println("WiFi disconnected");
      }
      const unsigned long now = millis();
      if (now - lastReconnectAttempt >= reconnectIntervalMs) {
        lastReconnectAttempt = now;
        WiFi.reconnect();
      }
    }

    vTaskDelay(pdMS_TO_TICKS(10));
  }

}

// ========================================
// 13B. REMOTE GATEWAY WS TASK
// ========================================
#if GW_MODE

WebSocketsClient gwSocket;

// Applies a gateway fan cmd to fanState under fanMutex. The fan task stays the
// only PWM writer; this mirrors handleFanControl's state edits because the WS
// path has no HTTP reply to send. Modes this build cannot run are rejected, so
// a stale remote command (e.g. turbo on 2.0.0) can never latch a bad state.
// Not `static`: the .ino builder hoists prototypes above the `#if GW_MODE`
// guard, so a static prototype whose definition is compiled out warns.
bool gwApplyFanCmd(JsonDocument &m, const char **error) {

  bool hasMode = false;
  FanMode newMode = FAN_MODE_AUTO;

  if (!m["mode"].isNull()) {

    const char *modeText =
      m["mode"].is<const char *>() ? m["mode"].as<const char *>() : "";

    if (strcmp(modeText, "auto") == 0) {
      newMode = FAN_MODE_AUTO;
    }
    else if (strcmp(modeText, "manual") == 0) {
      newMode = FAN_MODE_MANUAL;
    }
#if AI_MODE
    else if (strcmp(modeText, "ai") == 0) {
      newMode = FAN_MODE_AI;
    }
#endif
#if FAN_TURBO
    // Accepted only by the build that can actually drive it. The 2.0.0 image
    // therefore answers a stale turbo cmd with "bad fan cmd", which is what
    // makes the rollback a real downgrade rather than a hidden button.
    else if (strcmp(modeText, "turbo") == 0) {
      newMode = FAN_MODE_TURBO;
    }
#endif
    else {
      *error = "bad fan cmd";
      return false;
    }

    hasMode = true;
  }

  bool hasSpeed = false;
  int speed = 0;

  if (!m["speed"].isNull()) {

    if (!m["speed"].is<int>()) {
      *error = "bad fan cmd";
      return false;
    }

    speed = clampFanPercent(m["speed"].as<int>());
    hasSpeed = true;
  }

  if (!hasMode && !hasSpeed) {
    *error = "bad fan cmd";
    return false;
  }

  xSemaphoreTake(fanMutex, portMAX_DELAY);

  if (hasSpeed) {
    fanState.manualPercent = speed;
    fanState.mode = hasMode ? newMode : FAN_MODE_MANUAL;
  }
  else {
    fanState.mode = newMode;
  }

  const FanMode appliedMode = fanState.mode;
  const int manualPercent = fanState.manualPercent;

  xSemaphoreGive(fanMutex);

  Serial.printf("GW fan cmd: mode=%s manual=%d%%\n",
                fanModeName(appliedMode),
                manualPercent);

  return true;
}

void gwEvent(WStype_t type, uint8_t *payload, size_t len) {

  switch (type) {

    case WStype_CONNECTED: {

      JsonDocument hello;
      hello["type"] = "hello";
      hello["board"] = "board2";
      hello["fw"] = FIRMWARE_VERSION;

      String out;
      serializeJson(hello, out);
      gwSocket.sendTXT(out);

      Serial.println("GW connected");
      break;
    }

    case WStype_DISCONNECTED:
      Serial.println("GW disconnected");
      break;

    case WStype_TEXT: {

      JsonDocument m;

      if (deserializeJson(m, payload, len)) {
        return;
      }

      // Relayed Board 1 telemetry. The gateway rewrites the frame's type to
      // the board id (server/esp32-gw relay_board1), so the discriminator is
      // "board1", not "telemetry".
      if (m["type"] == "board1") {

        const bool ok = applyBoard1Telemetry(m);

        JsonDocument ack;
        ack["type"] = "ack";
        ack["op"] = "b1";
        ack["ok"] = ok;

        if (!ok) {
          ack["error"] = "bad b1 fields";
        }

        String out;
        serializeJson(ack, out);
        gwSocket.sendTXT(out);

        Serial.println(ok ? "GW: board1 telemetry"
                          : "GW b1 rejected: bad b1 fields");
        break;
      }

      if (m["type"] != "cmd") {
        return;
      }

      // Viewer "Check for update": flag it and ack at once. The HTTPS check and
      // the download belong to otaTask, never to this socket's loop.
      if (m["op"] == "ota") {

        otaCheckRequested = true;

        JsonDocument ack;
        ack["type"] = "ack";
        ack["op"] = "ota";
        ack["ok"] = true;

        String out;
        serializeJson(ack, out);
        gwSocket.sendTXT(out);

        Serial.println("GW cmd: ota check");
        break;
      }

      if (m["op"] != "fan") {
        return;
      }

      const char *error = nullptr;

      if (gwApplyFanCmd(m, &error)) {
        Serial.println("GW cmd: fan");
      }
      else {
        Serial.println("GW cmd rejected: bad fan cmd");
      }

      JsonDocument ack;
      ack["type"] = "ack";
      ack["op"] = "fan";
      ack["ok"] = (error == nullptr);

      if (error != nullptr) {
        ack["error"] = error;
      }

      String out;
      serializeJson(ack, out);
      gwSocket.sendTXT(out);
      break;
    }

    default:
      break;
  }
}

void wsTask(void *) {

  const TickType_t loopDelay = pdMS_TO_TICKS(10);
  bool started = false;
  uint32_t lastTelemetry = 0;

  for (;;) {

    if (WiFi.status() == WL_CONNECTED) {

      if (!started) {
        gwSocket.beginSSL(GW_HOST, GW_PORT, GW_PATH);  // wss through the tunnel
        // No fingerprint/CA given: arduinoWebSockets calls setInsecure()
        // internally on ESP32. Course build; pin the CA later.
        gwSocket.onEvent(gwEvent);
        gwSocket.setReconnectInterval(5000);           // server down: retry
        gwSocket.enableHeartbeat(15000, 3000, 2);
        started = true;
      }

      gwSocket.loop();

      if (gwSocket.isConnected() &&
          millis() - lastTelemetry >= GW_SEND_INTERVAL_MS) {

        lastTelemetry = millis();

        JsonDocument doc;
        buildTelemetry(doc);

        String out;
        serializeJson(doc, out);
        gwSocket.sendTXT(out);
      }
    }
    else if (started) {
      // Drop the socket while Wi-Fi is down; reconnect once it returns.
      gwSocket.disconnect();
      started = false;
    }

    vTaskDelay(loopDelay);
  }
}

#endif // GW_MODE

// ========================================
// 13C. AI FAN DECISION TASK
// ========================================
#if AI_MODE
// The blocking HTTPS call lives in its own task so a slow API delays the
// verdict, never the PWM. Every failed path leaves AI_FALLBACK: the previous
// verdict is discarded instead of latching.
void aiTask(void *) {
  WiFiClientSecure tls;
  tls.setInsecure();                       // course build; pin CA later
  HTTPClient http;
  http.setTimeout(AI_TIMEOUT_MS);

  const TickType_t period = pdMS_TO_TICKS(AI_INTERVAL_MS);
  TickType_t lastWake = xTaskGetTickCount();

  for (;;) {
    bool board1Online;
    float t, h;
    int airScore;

    xSemaphoreTake(board1Mutex, portMAX_DELAY);
    board1Online = board1Received &&
                   (millis() - lastBoard1Update < BOARD1_TIMEOUT_MS);
    t = temperature;
    h = humidity;
    xSemaphoreGive(board1Mutex);

    xSemaphoreTake(localReadingsMutex, portMAX_DELAY);
    airScore = latestLocalReadings.mqAirScore;
    xSemaphoreGive(localReadingsMutex);

    AiDecision verdict = AI_FALLBACK;
    float conf = 0;
    const char *reason = board1Online ? "network" : "board1 offline";

    if (board1Online && WiFi.status() == WL_CONNECTED) {
      if (http.begin(tls, AI_URL)) {
        http.addHeader("Content-Type", "application/json");
        JsonDocument body;
        body["temperature_c"] = t;
        body["humidity_pct"]  = h;
        body["air_score"]     = airScore;   // score, NOT mq135Value
        String out;
        serializeJson(body, out);

        const int code = http.POST(out);
        if (code == 200) {
          JsonDocument res;
          if (!deserializeJson(res, http.getString())) {
            const char *label = res["label"] | "";
            if (strcmp(label, "FAN_ON") == 0) {
              verdict = AI_ON;
            }
            else if (strcmp(label, "FAN_OFF") == 0) {
              verdict = AI_OFF;
            }
            if (verdict != AI_FALLBACK) {
              conf = res["confidence"] | 0.0f;
            }
            else {
              reason = "bad label";
            }
          }
          else {
            reason = "bad JSON";
          }
        }
        else {
          reason = "http error";             // 503 self-heals next cycle
          Serial.printf("AI: HTTP %d\n", code);
        }
        http.end();
      }
      else {
        reason = "begin failed";
      }
    }

    xSemaphoreTake(fanMutex, portMAX_DELAY);
    fanState.aiDecision = verdict;
    fanState.aiConfidence = conf;
    fanState.aiUpdatedMs = millis();
    xSemaphoreGive(fanMutex);

    Serial.printf("AI: %s %.3f (t=%.1f h=%.1f air=%d, %s)\n",
                  verdict == AI_ON ? "FAN_ON (ai)" :
                  verdict == AI_OFF ? "FAN_OFF (ai)" : "fallback",
                  conf, t, h, airScore, reason);

    xTaskDelayUntil(&lastWake, period);
  }
}
#endif // AI_MODE

// ========================================
// 13D. OTA PULL TASK
// ========================================
// Fifth task at priority 0 — below sensors, fan, comms and the AI/gateway
// pollers — so a download can never starve the PWM. The board pulls the
// manifest and flashes only itself, into the inactive slot: a failed, cut or
// corrupt download leaves the running firmware bootable.

// Reboot-safe state: the serial bench harness is idle and the fan is following
// its own AUTO logic instead of a hand-driven command.
static bool otaFanSafe() {

#if FAN_SERIAL_TEST
  if (sTest != TEST_IDLE) {
    return false;                 // never reset away from a running bench test
  }
#endif

  xSemaphoreTake(fanMutex, portMAX_DELAY);
  const bool autoMode = fanState.mode == FAN_MODE_AUTO;
  xSemaphoreGive(fanMutex);

  return autoMode;
}

// One /version query. True when the host offers a version other than this
// build's (downgrades included: rolling back is publishing the old number).
// The version socket is closed before the caller opens the download one.
static bool otaVersionDiffers(char *latest, size_t latestSize) {

  WiFiClientSecure tls;
  tls.setInsecure();              // course build; pin the CA later

  HTTPClient http;
  http.setConnectTimeout(OTA_VERSION_TIMEOUT_MS);
  http.setTimeout(OTA_VERSION_TIMEOUT_MS);

  bool differs = false;

  if (http.begin(tls, String(OTA_HOST_URL) + "/version?board=" FIRMWARE_BOARD_ID)) {

    const int code = http.GET();

    if (code == 200) {

      JsonDocument doc;

      if (!deserializeJson(doc, http.getString()) &&
          doc["version"].is<const char *>()) {

        const char *version = doc["version"];
        snprintf(latest, latestSize, "%s", version);

        // An empty version is a malformed manifest, not a new build.
        if (strlen(version) > 0) {
          differs = strcmp(version, FIRMWARE_VERSION) != 0;
        }
      }
      else {
        Serial.println(F("OTA: bad version JSON"));
      }
    }
    else if (code > 0) {
      Serial.printf("OTA: version HTTP %d\n", code);
    }
    // code <= 0 = host unreachable: stay silent, try again next interval.
  }

  http.end();
  tls.stop();

  return differs;
}

// True once the heap can serve Update's 4 KB buffer plus the download's own
// allocations. Called in a short wait loop before starting a pull.
static bool otaHeapReady() {

  return ESP.getFreeHeap() >= OTA_MIN_FREE_HEAP &&
         ESP.getMaxAllocHeap() >= OTA_MIN_LARGEST_BLOCK;
}

// One update check, shared by the poll timer and the viewer's instant cmd.
void otaRunCheck() {

  // Claim the Update partition first, then check the other side: the upload
  // route checks this flag before it claims the partition, so the two can
  // never both write (see handleOtaUpload).
  otaPullActive = true;

  if (otaUploadActive) {
    Serial.println(F("OTA: skipped, dashboard upload running"));
  }
  else if (!otaFanSafe()) {
    // A bench test or a hand-driven fan means someone is at the board.
    Serial.println(F("OTA: skipped, fan busy"));
  }
  else {

    // The check's own TLS handshake needs the same heap the AI task is using
    // in 5 s bursts; wait for one of its gaps before opening the socket.
    if (!otaHeapReady()) {

      const uint32_t waitedFrom = millis();

      Serial.printf("OTA: heap %u, largest %u - waiting\n",
                    (unsigned)ESP.getFreeHeap(),
                    (unsigned)ESP.getMaxAllocHeap());

      while (!otaHeapReady() && (uint32_t)(millis() - waitedFrom) < OTA_HEAP_WAIT_MS) {
        vTaskDelay(pdMS_TO_TICKS(250));
      }

      Serial.printf("OTA: heap %u, largest %u after %u ms\n",
                    (unsigned)ESP.getFreeHeap(),
                    (unsigned)ESP.getMaxAllocHeap(),
                    (unsigned)(millis() - waitedFrom));
    }

    char latest[24] = {0};

    if (otaVersionDiffers(latest, sizeof(latest))) {

      Serial.printf("OTA: v%s -> v%s, updating\n",
                    FIRMWARE_VERSION, latest);

      for (int attempt = 1; attempt <= OTA_UPDATE_ATTEMPTS; ++attempt) {

        WiFiClientSecure tls;
        tls.setInsecure();

        const t_httpUpdate_return result = httpUpdate.update(
          tls, String(OTA_HOST_URL) + "/firmware/" FIRMWARE_BOARD_ID ".bin",
          FIRMWARE_VERSION);

        // HTTP_UPDATE_OK never returns: the board has already rebooted.
        if (result != HTTP_UPDATE_FAILED) {
          break;
        }

        Serial.printf("OTA failed: %s (update err %d, attempt %d/%d, heap %u, largest %u)\n",
                      httpUpdate.getLastErrorString().c_str(),
                      httpUpdate.getLastError(),
                      attempt, OTA_UPDATE_ATTEMPTS,
                      (unsigned)ESP.getFreeHeap(),
                      (unsigned)ESP.getMaxAllocHeap());

        // A failed Update.begin() has written nothing, so a retry is safe.
        if (attempt < OTA_UPDATE_ATTEMPTS) {
          vTaskDelay(pdMS_TO_TICKS(3000));
        }
      }
    }
  }

  otaPullActive = false;
}

void otaTask(void *) {

  // Due immediately: the first loop iteration that finds Wi-Fi up runs a check,
  // so a reset forces one even in the 10-minute build. The 250 ms tick is what
  // lets a viewer {"op":"ota"} cmd run within a second instead of at the poll.
  uint32_t nextCheckMs = 0;
  const TickType_t tick = pdMS_TO_TICKS(250);

  for (;;) {

    if (WiFi.status() == WL_CONNECTED) {

      const uint32_t now = millis();
      const bool due = (int32_t)(now - nextCheckMs) >= 0;

      if (due || otaCheckRequested) {

        otaCheckRequested = false;      // one check per request, even if skipped

        if (due) {
          nextCheckMs = now + (uint32_t)OTA_CHECK_INTERVAL_MS;
        }

        otaRunCheck();
      }
    }

    vTaskDelay(tick);
  }
}

// ========================================
// 14. SENSOR TASK
// ========================================
void sensorTask(void *) {
  const TickType_t sampleInterval = pdMS_TO_TICKS(250);
  TickType_t lastWakeTime = xTaskGetTickCount();

  for (;;) {
    const LocalSensorReadings readings = readLocalSensors();

    xSemaphoreTake(localReadingsMutex, portMAX_DELAY);
    latestLocalReadings = readings;
    xSemaphoreGive(localReadingsMutex);

#if !FAN_SERIAL_TEST
    const int voltageSampleCount = 16;
    unsigned int voltageSumMv = 0;

    for (int i = 0; i < voltageSampleCount; i++) {
      voltageSumMv += analogReadMilliVolts(SOUND_PIN);
      delayMicroseconds(1000);
    }

    const unsigned int soundAoAverageMv =
      (voltageSumMv + voltageSampleCount / 2) / voltageSampleCount;

    Serial.printf("MQ ADC: %d | Air Score: %d | Air Level: %s"
                  " | Sound RMS: %.2f | Sound dB (estimated): %.1f"
                  " | Sound ADC Min: %d | Sound ADC Max: %d | Sound AO Avg: %u mV"
                  " | Sound DO raw: %d (detected: %d)\n",
                  readings.mq135Value, readings.mqAirScore, getAirQualityLevel(readings.mqAirScore),
                  readings.soundRms, readings.soundDb,
                  readings.soundAdcMin, readings.soundAdcMax, soundAoAverageMv,
                  readings.soundDoRaw, readings.soundDetected);
#endif

    xTaskDelayUntil(&lastWakeTime, sampleInterval);
  }
}

// ========================================
// 14B. FAN TASK
// ========================================
// The only place that touches the fan PWM output.
void fanTask(void *) {
  const TickType_t interval = pdMS_TO_TICKS(250);
  TickType_t lastWakeTime = xTaskGetTickCount();
  int lastLoggedPercent = -1;

  for (;;) {

    // Local air quality
    xSemaphoreTake(localReadingsMutex, portMAX_DELAY);
    const int airScore = latestLocalReadings.mqAirScore;
    xSemaphoreGive(localReadingsMutex);

    // Board 1 temperature
    xSemaphoreTake(board1Mutex, portMAX_DELAY);
    const bool tempValid =
      board1Received &&
      (millis() - lastBoard1Update < BOARD1_TIMEOUT_MS);
    const float tempC = temperature;
    xSemaphoreGive(board1Mutex);

    // Decide + apply
    xSemaphoreTake(fanMutex, portMAX_DELAY);

    int target;

    if (fanState.mode == FAN_MODE_MANUAL) {
      target = fanState.manualPercent;
    }
#if FAN_TURBO
    else if (fanState.mode == FAN_MODE_TURBO) {
      target = 100;   // full duty, overrides AI/AUTO exactly like MANUAL does
    }
#endif
    else {
      target = calculateAutoPercent(fanState, tempValid, tempC, airScore);
    }

    fanState.appliedPercent = fanWritePercent(target);
    const int applied = fanState.appliedPercent;
    const FanMode mode = fanState.mode;

    xSemaphoreGive(fanMutex);

    if (applied != lastLoggedPercent) {
      lastLoggedPercent = applied;
      Serial.printf("Fan: %d%% (%s)\n", applied, fanModeName(mode));
    }

    xTaskDelayUntil(&lastWakeTime, interval);
  }
}

// ========================================
// 15. SETUP AND MAIN LOOP
// ========================================
void setup() {
  Serial.begin(115200);
  Serial.println("\n===== BOARD 2 STARTING =====");
  Serial.printf("FW %s v%s\n", FIRMWARE_BOARD_ID, FIRMWARE_VERSION);
  // Baseline for the OTA heap gate: a pull needs free heap + largest block.
  Serial.printf("Heap at boot: %u free, %u largest\n",
                (unsigned)ESP.getFreeHeap(), (unsigned)ESP.getMaxAllocHeap());

#if FAN_SERIAL_TEST
  serialHelp();
#endif

  // Fan output first, so the pin is driven to a known "off" state
  fanPwmInit();

  analogReadResolution(12);
  analogSetPinAttenuation(MQ135_PIN, ADC_11db);
  analogSetPinAttenuation(SOUND_PIN, ADC_0db);
  pinMode(MQ135_PIN, INPUT);
  pinMode(SOUND_PIN, INPUT);
  // Defined idle level while DO is still unwired
  pinMode(SOUND_DO_PIN, INPUT_PULLDOWN);

  localReadingsMutex = xSemaphoreCreateMutex();
  board1Mutex = xSemaphoreCreateMutex();
  fanMutex = xSemaphoreCreateMutex();
  if (localReadingsMutex == nullptr || board1Mutex == nullptr || fanMutex == nullptr) {
    Serial.println("Failed to create mutexes");
    return;
  }

  if (xTaskCreate(sensorTask, "Sensors", 4096, nullptr, 1, nullptr) != pdPASS) {
    Serial.println("Failed to start sensor task");
    return;
  }

  if (xTaskCreate(fanTask, "Fan", 4096, nullptr, 1, nullptr) != pdPASS) {
    Serial.println("Failed to start fan task");
  }

#if FAN_SERIAL_TEST
  if (xTaskCreate(serialTask, "SerialTest", 4096, nullptr, 1, nullptr) != pdPASS) {
    Serial.println("Failed to start serial test task");
  }
#endif

  if (xTaskCreate(communicationTask, "WiFiWeb", 8192, nullptr, 1, nullptr) != pdPASS) {
    Serial.println("Failed to start communication task");
  }

#if GW_MODE
  // 8 KB: the TLS handshake for the gateway socket runs in this task.
  if (xTaskCreate(wsTask, "Gateway", 8192, nullptr, 1, nullptr) != pdPASS) {
    Serial.println("Failed to start gateway task");
  }
#endif

#if AI_MODE
  // 8 KB: the TLS handshake for the HTTPS classify request runs here too.
  if (xTaskCreate(aiTask, "AI", 8192, nullptr, 1, nullptr) != pdPASS) {
    Serial.println("Failed to start AI task");
  }
#endif

  // Lowest priority on purpose (0): the OTA check must never delay the fan or
  // the sensors. 8 KB stack for the TLS handshakes around the download.
  if (xTaskCreate(otaTask, "OTA", 8192, nullptr, 0, nullptr) != pdPASS) {
    Serial.println("Failed to start OTA task");
  }
}

void loop() {
  vTaskDelay(pdMS_TO_TICKS(1000));
}
