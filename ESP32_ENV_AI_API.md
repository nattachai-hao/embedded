# ESP32 Environmental AI — HTTP API

Remote inference endpoint for the IoT Environmental Monitoring System. The ESP32
boards post their sensor readings here and get back a fan decision, instead of
running a model on the MCU.

| | |
|---|---|
| Base URL | `https://embed-ai.siravidthongsook.net` |
| Protocol | HTTPS (Cloudflare Tunnel → `127.0.0.1:8099` on the home server) |
| Content type | `application/json` for requests and responses |
| Auth | None today — the URL is public. See [Security](#8-security) |
| Model | Edge Impulse `ESP32_Environmental_Monitoring_AI_Fans`, project 1163311, deploy v2 |
| Version | `1.0` (`server_version` header / `esp32-env-ai/1.0`) |

---

## 1. What the model does

A 3-input classification impulse that predicts whether the fan should be on.

```
temperature_c ─┐
humidity_pct  ─┼─► impulse ─► FAN_OFF (label "0") / FAN_ON (label "1")
air_score     ─┘
```

Feature order is fixed by the impulse DSP, and the API reassembles it for you:

```
temperature_c + humidity_pct + air_score
```

| Feature | Unit | Range | Source |
|---|---|---|---|
| `temperature_c` | °C | ~24–40 | Board 1 DHT22 → Board 2 |
| `humidity_pct` | % RH | ~40–95 | Board 1 DHT22 → Board 2 |
| `air_score` | 0–100, higher is better | 0–100 | Board 2 `mqAirScore` (MQ-135), **not** the raw ADC value |

> `air_score` is the computed score, not `mq135Value`. Sending `1800` (an ADC
> reading) instead of `55` (a score) will not error, but the answer will be
> meaningless.

The impulse labels are `"0"` and `"1"`. This API maps them to `FAN_OFF` /
`FAN_ON` and always reports `raw_label` too, so you can cross-check against
Edge Impulse Studio.

---

## 2. `GET /health`

Liveness plus model identity. Use it to confirm the endpoint is up and that the
deployed impulse still has the shape your firmware expects.

```sh
curl -s https://embed-ai.siravidthongsook.net/health
```

```json
{
  "status": "ok",
  "model": {
    "name": "ESP32_Environmental_Monitoring_AI_Fans",
    "labels": ["0", "1"],
    "input_features": 3,
    "deploy_version": 2
  },
  "features": ["temperature_c", "humidity_pct", "air_score"],
  "uptime_s": 303.3,
  "restarts": 1
}
```

| Field | Meaning |
|---|---|
| `status` | `ok` when the impulse runner process is alive, `degraded` otherwise |
| `model.labels` | raw impulse labels, in impulse order |
| `model.input_features` | must stay `3`; if it changes, the API contract changed |
| `features` | the feature order this API sends to the impulse |
| `uptime_s` | seconds since the current runner process started |
| `restarts` | how many times the runner has been respawned |

`restarts` climbing over minutes means the runner is dying — check the server
log before trusting classifications.

Always `200`, even when `status` is `degraded`; check the body, not just the
status code.

---

## 3. `POST /classify`

Classify one reading.

```sh
curl -s -X POST https://embed-ai.siravidthongsook.net/classify \
  -H 'Content-Type: application/json' \
  -d '{"temperature_c":33.0,"humidity_pct":70.0,"air_score":45.0}'
```

```json
{
  "features": [33.0, 70.0, 45.0],
  "label": "FAN_ON",
  "raw_label": "1",
  "confidence": 0.9959,
  "scores": {
    "FAN_OFF": 0.0041,
    "FAN_ON": 0.9959
  }
}
```

| Field | Type | Meaning |
|---|---|---|
| `features` | number[3] | the exact values the impulse saw, in impulse order |
| `label` | string | `FAN_ON` or `FAN_OFF` |
| `raw_label` | string | impulse label, `"1"` or `"0"` |
| `confidence` | number | probability of `label`, 0–1, rounded to 4 decimals |
| `scores` | object | both class probabilities, rounded to 4 decimals |

`scores` always contains both classes and sums to ~1.

### 3.1 Request body forms

Three accepted shapes, in order of preference.

**A. Named fields** (clearest, use this in new firmware):

```json
{"temperature_c": 33.0, "humidity_pct": 70.0, "air_score": 45.0}
```

**B. Board 2 field names** (drop-in with `/api/sensors` payloads):

```json
{"temp": 24.5, "hum": 55.0, "mqScore": 90.0}
```

Accepted aliases, all case-insensitive:

| Canonical | Aliases |
|---|---|
| `temperature_c` | `temperature`, `temp` |
| `humidity_pct` | `humidity`, `hum` |
| `air_score` | `air`, `airscore`, `air_quality`, `mq_score`, `mqscore` |

**C. Positional features** (when you already hold an array):

```json
{"features": [33.0, 70.0, 45.0]}
```

`features: [temperature_c, humidity_pct, air_score]` — wrong order gives a
wrong answer with no error, so prefer form A.

All fields are required; extra keys are ignored. Body must be a JSON object,
≤ 4096 bytes.

---

## 4. Errors

JSON body in every case: `{"error": "..."}`.

| Status | When | Body example |
|---|---|---|
| `400` | missing/invalid fields, bad JSON, oversized body, non-object body | `{"error": "missing fields: humidity_pct, air_score; send features: temperature_c, humidity_pct, air_score"}` |
| `404` | wrong path | `{"error": "not found"}` |
| `503` | impulse runner timed out or exited | `{"error": "TimeoutError: no response from impulse runner"}` |

A `503` is usually self-healing: the API kills the dead runner and restarts it
on the next request (that is what `restarts` counts). Retry once after ~1 s; if
it repeats, `/health` will show `degraded`.

Validation happens before inference, so a `400` costs no model time.

---

## 5. Firmware example (ESP32, Arduino)

Blocking call, mirrors `Board1/board1.ino`'s `HTTPClient` style.

```cpp
#include <WiFiClientSecure.h>
#include <HTTPClient.h>
#include <ArduinoJson.h>

static const char* AI_URL = "https://embed-ai.siravidthongsook.net/classify";

// Returns "FAN_ON", "FAN_OFF", or "" on failure.
String classifyAir(float temperatureC, float humidityPct, int airScore) {
  if (WiFi.status() != WL_CONNECTED) return "";

  WiFiClientSecure client;
  client.setInsecure();  // skips cert validation; pin the CA for production

  HTTPClient http;
  http.setTimeout(8000);
  if (!http.begin(client, AI_URL)) return "";

  http.addHeader("Content-Type", "application/json");

  JsonDocument doc;
  doc["temperature_c"] = temperatureC;
  doc["humidity_pct"]  = humidityPct;
  doc["air_score"]     = airScore;

  String body;
  serializeJson(doc, body);

  int code = http.POST(body);
  String label = "";
  if (code == 200) {
    JsonDocument res;
    if (!deserializeJson(res, http.getString())) {
      label = res["label"].as<String>();
    }
  }
  http.end();
  return label;
}
```

Notes:

- `setInsecure()` buys you nothing security-wise; embed the Cloudflare CA or use
  `WiFiClient` + plain HTTP against a LAN address if the board never leaves home.
- Tunnel round trip measured from outside: **~200 ms min, ~310 ms median,
  ~390 ms max** per request. Do not call it in a tight loop; classify on the
  same cadence as the fan decision (a few seconds) and cache the result.
- The endpoint is stateless. Calling it twice with the same input returns the
  same answer.

---

## 6. Python example

```python
import requests

r = requests.post(
    "https://embed-ai.siravidthongsook.net/classify",
    json={"temperature_c": 31.0, "humidity_pct": 72.0, "air_score": 58},
    timeout=10,
)
r.raise_for_status()
print(r.json()["label"], r.json()["confidence"])
```

---

## 7. Limits and behaviour

| Property | Value |
|---|---|
| Concurrency | serialised inside the service (one impulse runner, one request at a time); callers queue |
| Throughput | ~10 req/s sequential over the tunnel, more from the LAN |
| Latency | ~200–390 ms over the public URL, ~110 ms from the host itself |
| Request size | 4 KB max |
| Memory | container capped at 512 MB, uses ~48 MB |
| Timeout | impulse response 10 s, then `503` |

If you need higher throughput, put a batch endpoint in front of the runner —
one JSON line per sample is already the impulse runner's native protocol.

---

## 8. Security

**The URL is public and unauthenticated.** Anyone who knows it can call
`/classify` and `/health`. That is acceptable for a stateless classifier with no
sensitive data, but it means:

- Do not reuse this path for anything stateful (fan commands, config writes).
- Rate limiting is not configured. If it starts getting abused, the cheapest
  fixes are a Cloudflare Access policy on the hostname, or a shared token
  header checked in the API.
- `POST /api/fan` on Board 2 stays on the LAN; this endpoint only returns a
  prediction, it never actuates hardware.

---

## 9. Operations

| Item | Value |
|---|---|
| Server | `siravid.cloudflare` (home server) |
| Stack | `/srv/apps/esp32-env-ai` (`compose.yaml`, `app/main.py`, `model.eim`) |
| Container | `esp32-env-ai-api`, image `esp32-env-ai:2026-12-04` |
| Bind | `127.0.0.1:8099` (public only through the tunnel) |
| Runbook | `/srv/home-infra/docs/runbooks/esp32-env-ai.md` |
| Inventory | `/srv/home-infra/inventory/services.yaml` → `esp32-env-ai` |

The impulse binary is not in git. After retraining in Edge Impulse Studio,
export the Linux (x86_64) deployment, then:

```sh
cp <new>.eim /srv/apps/esp32-env-ai/model.eim
cd /srv/apps/esp32-env-ai && docker compose up -d --build
curl -s http://127.0.0.1:8099/health   # labels/features must still match this doc
```

---

## 10. Changelog

| Date | Version | Change |
|---|---|---|
| 2026-12-04 | 1.0 | First deployment: `GET /health`, `POST /classify`, impulse `ESP32_Environmental_Monitoring_AI_Fans` deploy v2 behind `embed-ai.siravidthongsook.net` |
