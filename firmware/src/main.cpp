// LifeLink 360 - Ambulance node (ESP32-S3, Wokwi simulation)
// Reads 5 inputs (4 potentiometers + NTC), simulates GPS along a route, and POSTs one JSON
// reading per second to the Flask backend. If the network or server is down, readings are
// buffered in RAM and re-sent (oldest first) when the connection returns.
#include <Arduino.h>
#include <math.h>
#include <time.h>
#include <sys/time.h>
#include <esp_system.h>
#include <WiFi.h>
#include <WiFiClientSecure.h>
#include <HTTPClient.h>

// ------------------------------------------------------------------ settings
const char* WIFI_SSID     = "Wokwi-GUEST";
const char* WIFI_PASSWORD = "";

// Pick ONE server route:
//  1) Wokwi private gateway to a server on your PC (check your Wokwi plan supports this):
const char* SERVER_URL = "http://host.wokwi.internal:5000/api/patient-data";
//  2) A public https tunnel such as ngrok:  "https://YOUR-NAME.ngrok-free.dev/api/patient-data"

const char* API_KEY      = "";        // set the same value as LIFELINK_API_KEY on the server (or leave empty)
const char* AMBULANCE_ID = "AMB001";

// ------------------------------------------------------------------ pins
const int HEART_RATE_PIN = 4;
const int SPO2_PIN       = 5;
const int SYS_BP_PIN     = 6;
const int DIA_BP_PIN     = 7;
const int TEMP_PIN       = 8;
const int WARNING_LED    = 19;

// ------------------------------------------------------------------ simulated GPS route (sample coordinates, replace with yours)
const double WP[][2] = {{11.2740, 77.5790}, {11.2800, 77.5900}, {11.2850, 77.6010}};
const int    WP_N = 3;
const double SPEED_MPS = 11.1;          // about 40 km/h
double segLen[WP_N - 1];
double totalLen = 0, routeDist = 0;

// ------------------------------------------------------------------ offline buffer
const int BUF_SIZE = 40, PAYLOAD_MAX = 400;
char ringBuf[BUF_SIZE][PAYLOAD_MAX];
int bufHead = 0, bufCount = 0;

// ------------------------------------------------------------------ state
char tripId[40];
unsigned long seqNo = 0, lastLoopMs = 0, lastWifiTry = 0;

struct Vitals { float hr, spo2, sys, dia, temp; };

// ------------------------------------------------------------------ helpers
float mapf(float x, float a, float b, float c, float d) { return (x - a) * (d - c) / (b - a) + c; }

// Wokwi NTC module (10k NTC, beta 3950, 10k divider) -> degrees C. A straight line (mapf) is wrong here:
// the NTC's resistance falls as it gets hotter, so the curve must be inverted with the beta equation.
float ntcToCelsius(float adc10) {
  const float BETA = 3950.0f;
  float a = constrain(adc10, 1.0f, 1022.0f);
  return 1.0f / (logf(a / (1023.0f - a)) / BETA + 1.0f / 298.15f) - 273.15f;
}

double haversineM(double la1, double lo1, double la2, double lo2) {
  const double R = 6371000.0, k = M_PI / 180.0;
  double dp = (la2 - la1) * k, dl = (lo2 - lo1) * k;
  double a = sin(dp / 2) * sin(dp / 2) + cos(la1 * k) * cos(la2 * k) * sin(dl / 2) * sin(dl / 2);
  return 2 * R * asin(sqrt(a));
}

void positionAt(double dist, double& lat, double& lng) {
  double acc = 0;
  for (int i = 0; i < WP_N - 1; i++) {
    if (dist <= acc + segLen[i]) {
      double f = (dist - acc) / segLen[i];
      lat = WP[i][0] + (WP[i + 1][0] - WP[i][0]) * f;
      lng = WP[i][1] + (WP[i + 1][1] - WP[i][1]) * f;
      return;
    }
    acc += segLen[i];
  }
  lat = WP[WP_N - 1][0];
  lng = WP[WP_N - 1][1];
}

unsigned long epochSeconds() {
  time_t t = time(nullptr);
  return t > 1700000000 ? (unsigned long)t : 0;   // 0 means the clock is not synced yet
}

// Same "abnormal" limits as the backend rules.py: HR 50-120, SpO2 >= 92, systolic 90-160,
// diastolic 50-110, temp <= 38.6. (The backend decides Stable / Elevated / Critical; this only drives the LED.)
bool isAlert(const Vitals& v) {
  return v.hr > 120 || v.hr < 50 || v.spo2 < 92 || v.sys > 160 || v.sys < 90 ||
         v.dia > 110 || v.dia < 50 || v.temp > 38.6;
}

// ------------------------------------------------------------------ buffer
void bufPush(const char* s) {
  if (bufCount == BUF_SIZE) { bufHead = (bufHead + 1) % BUF_SIZE; bufCount--; }   // drop the oldest
  strncpy(ringBuf[(bufHead + bufCount) % BUF_SIZE], s, PAYLOAD_MAX - 1);
  ringBuf[(bufHead + bufCount) % BUF_SIZE][PAYLOAD_MAX - 1] = 0;
  bufCount++;
}
void bufPop() { bufHead = (bufHead + 1) % BUF_SIZE; bufCount--; }

// ------------------------------------------------------------------ networking
void connectWiFi(int attempts) {
  Serial.println("Connecting to Wi-Fi...");
  WiFi.begin(WIFI_SSID, WIFI_PASSWORD);
  for (int i = 0; i < attempts && WiFi.status() != WL_CONNECTED; i++) { delay(500); Serial.print("."); }
  Serial.println();
  if (WiFi.status() == WL_CONNECTED) { Serial.print("Wi-Fi connected, IP: "); Serial.println(WiFi.localIP()); }
  else Serial.println("Wi-Fi not connected. Readings will be buffered.");
}

void syncTime() {
  configTime(0, 0, "pool.ntp.org", "time.nist.gov");
  for (int i = 0; i < 16 && epochSeconds() == 0; i++) delay(500);
  Serial.println(epochSeconds() ? "Clock synced (NTP)." : "Clock not synced; the server will use its own receive time.");
}

// Returns true on HTTP 2xx. code gets the HTTP status (negative = network error).
bool postJson(const char* body, int& code, String& resp) {
  HTTPClient http;
  WiFiClient plain;
  WiFiClientSecure secure;
  bool began;
  if (String(SERVER_URL).startsWith("https")) {
    secure.setInsecure();                // demo only: use a real certificate check in any real deployment
    began = http.begin(secure, SERVER_URL);
  } else {
    began = http.begin(plain, SERVER_URL);
  }
  if (!began) { code = -1; resp = "begin failed"; return false; }
  http.addHeader("Content-Type", "application/json");
  if (strlen(API_KEY)) http.addHeader("X-API-Key", API_KEY);
  http.addHeader("ngrok-skip-browser-warning", "true");
  http.setTimeout(4000);
  code = http.POST((uint8_t*)body, strlen(body));
  resp = code > 0 ? http.getString() : HTTPClient::errorToString(code);
  http.end();
  return code >= 200 && code < 300;
}

// ------------------------------------------------------------------ payload
void buildPayload(char* out, size_t n, const Vitals& v, double lat, double lng, bool alert, bool buffered) {
  snprintf(out, n,
    "{\"ambulance_id\":\"%s\",\"trip_id\":\"%s\",\"seq\":%lu,\"ts\":%lu,"
    "\"heart_rate\":%.1f,\"spo2\":%.1f,\"systolic_bp\":%.1f,\"diastolic_bp\":%.1f,\"temperature\":%.1f,"
    "\"lat\":%.6f,\"lng\":%.6f,\"speed_kmh\":%.1f,\"status\":\"%s\",\"buffered\":%s}",
    AMBULANCE_ID, tripId, seqNo, epochSeconds(),
    v.hr, v.spo2, v.sys, v.dia, v.temp, lat, lng,
    routeDist >= totalLen ? 0.0 : SPEED_MPS * 3.6, alert ? "ALERT" : "NORMAL", buffered ? "true" : "false");
}

// ------------------------------------------------------------------ setup
void setup() {
  Serial.begin(115200);
  delay(1000);
  analogReadResolution(10);
  pinMode(WARNING_LED, OUTPUT);
  randomSeed(micros());

  connectWiFi(30);
  if (WiFi.status() == WL_CONNECTED) syncTime();

  unsigned long e = epochSeconds();
  // time-based when the clock synced (NTP); otherwise a random number, so each run is still a new trip
  snprintf(tripId, sizeof(tripId), "TRIP-%s-%lu", AMBULANCE_ID, e ? e : (unsigned long)esp_random());

  for (int i = 0; i < WP_N - 1; i++) {
    segLen[i] = haversineM(WP[i][0], WP[i][1], WP[i + 1][0], WP[i + 1][1]);
    totalLen += segLen[i];
  }
  lastLoopMs = millis();

  Serial.println("========================================");
  Serial.println("      LIFELINK 360 - AMBULANCE NODE");
  Serial.print("Trip: "); Serial.println(tripId);
  Serial.println("========================================");
}

// ------------------------------------------------------------------ loop
void loop() {
  if (WiFi.status() != WL_CONNECTED && millis() - lastWifiTry > 10000) {
    lastWifiTry = millis();
    connectWiFi(8);
  }

  unsigned long now = millis();
  float dt = (now - lastLoopMs) / 1000.0f;
  lastLoopMs = now;
  routeDist = min(totalLen, routeDist + SPEED_MPS * dt);
  double lat, lng;
  positionAt(routeDist, lat, lng);

  // Pots are mapped to ranges wide enough to reach every alert condition.
  float t = now / 1000.0f;
  Vitals v;
  v.hr   = mapf(analogRead(HEART_RATE_PIN), 0, 1023, 40, 160) + sin(t * 0.7f) * 2 + random(-1, 2);
  v.spo2 = mapf(analogRead(SPO2_PIN),       0, 1023, 80, 100) + sin(t * 0.4f) * 0.4f;
  v.sys  = mapf(analogRead(SYS_BP_PIN),     0, 1023, 80, 200) + sin(t * 0.5f) * 2 + random(-1, 2);
  v.dia  = mapf(analogRead(DIA_BP_PIN),     0, 1023, 50, 120) + sin(t * 0.45f) * 1.5f;
  v.temp = ntcToCelsius(analogRead(TEMP_PIN)) + sin(t * 0.15f) * 0.1f;   // NTC slider in Wokwi = real degrees C
  v.hr   = constrain(v.hr, 40, 160);
  v.spo2 = constrain(v.spo2, 80, 100);
  v.sys  = constrain(v.sys, 80, 200);
  v.dia  = constrain(v.dia, 50, 120);
  v.temp = constrain(v.temp, 30, 45);

  bool alert = isAlert(v);
  digitalWrite(WARNING_LED, alert ? HIGH : LOW);
  seqNo++;

  Serial.println("----------------------------------------");
  Serial.printf("HR %.0f bpm | SpO2 %.1f %% | BP %.0f/%.0f | Temp %.1f C | %s\n",
                v.hr, v.spo2, v.sys, v.dia, v.temp, alert ? "ALERT" : "NORMAL");
  Serial.printf("GPS %.6f, %.6f | route %.0f/%.0f m | buffered: %d\n", lat, lng, routeDist, totalLen, bufCount);

  char body[PAYLOAD_MAX];
  buildPayload(body, sizeof(body), v, lat, lng, alert, false);

  int code = -1;
  String resp;
  bool sent = (WiFi.status() == WL_CONNECTED) && postJson(body, code, resp);
  Serial.printf("HTTP %d %s\n", code, resp.c_str());

  if (!sent) {
    if (code <= 0 || code >= 500) {          // network or server problem: keep it and retry later
      buildPayload(body, sizeof(body), v, lat, lng, alert, true);
      bufPush(body);
      Serial.println("Not delivered: reading buffered.");
    } else {
      Serial.println("Server rejected this reading (not buffered).");
    }
  } else {
    for (int i = 0; i < 3 && bufCount > 0; i++) {   // send up to 3 old readings per second until caught up
      int c2; String r2;
      bool ok = postJson(ringBuf[bufHead], c2, r2);
      if (ok || (c2 >= 400 && c2 < 500)) { bufPop(); if (ok) Serial.println("Flushed one buffered reading."); }
      else break;
    }
  }
  delay(1000);
}
