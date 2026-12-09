#include <Arduino.h>
#include <WiFi.h>
#include <WebServer.h>
#include <driver/gpio.h>
#include <driver/ledc.h>
#include <esp_system.h>
#include <cmath>
#include <cstdlib>
#include <cerrno>
#include <atomic>
#include "Profile.h"
#include "CommandGate.h"
#if RF_CAMERA_PROFILE
#include "esp_camera.h"
#include "img_converters.h"
#endif

WebServer server(80);
String bootId, sessionId, lastZone, cameraInfo("disabled"), lastCommand;
uint32_t lastSeq = 0, proximityEvent = 0, lastPing = 0;
float lastAngle = 0, distanceCm = -1, previousDistance = -1;
bool servoReady = false, cameraReady = false, sonarReady = false, wasConnected = false;
std::atomic<bool> lostWifi(false);

String newId() {
  char id[17];
  snprintf(id, sizeof(id), "%08lx%08lx", (unsigned long)esp_random(), (unsigned long)esp_random());
  return String(id);
}

void resetSession() {
  sessionId = "";
  lastCommand = "";
  lastSeq = 0;
}

void reply(int code, const String &json) {
  server.sendHeader("Cache-Control", "no-store");
  server.send(code, "application/json", json);
}

bool writable() {
  if (strlen(RF_CONTROL_TOKEN) && server.header("X-ReFind-Token") != RF_CONTROL_TOKEN) {
    reply(403, "{\"error\":\"token\"}");
    return false;
  }
  if (lostWifi.load() || !wasConnected || WiFi.status() != WL_CONNECTED ||
      server.arg("boot_id") != bootId) {
    reply(409, "{\"error\":\"connection changed\"}");
    return false;
  }
  if (!servoReady) {
    reply(503, "{\"error\":\"servo disabled\"}");
    return false;
  }
  return true;
}

bool validPins() {
  const int pins[] = {RF_SERVO_GPIO, RF_TRIG_GPIO, RF_ECHO_GPIO,
#if RF_CAMERA_PROFILE
    RF_CAM_PWDN, RF_CAM_RESET, RF_CAM_XCLK, RF_CAM_SDA, RF_CAM_SCL, RF_CAM_D0, RF_CAM_D1,
    RF_CAM_D2, RF_CAM_D3, RF_CAM_D4, RF_CAM_D5, RF_CAM_D6, RF_CAM_D7, RF_CAM_VSYNC, RF_CAM_HREF, RF_CAM_PCLK,
#endif
  };
  for (size_t i = 0; i < sizeof(pins)/sizeof(pins[0]); ++i) {
    if (pins[i] < 0) continue;
    if (!GPIO_IS_VALID_GPIO(pins[i])) return false;
    for (size_t j = 0; j < i; ++j) if (pins[j] == pins[i]) return false;
  }
  return (RF_SERVO_GPIO < 0 || GPIO_IS_VALID_OUTPUT_GPIO(RF_SERVO_GPIO)) &&
         (RF_TRIG_GPIO < 0 || GPIO_IS_VALID_OUTPUT_GPIO(RF_TRIG_GPIO));
}

bool initServo() {
  if (RF_SERVO_GPIO < 0) return false;
  ledc_timer_config_t timer = {};
  timer.speed_mode = LEDC_LOW_SPEED_MODE;
  timer.timer_num = LEDC_TIMER_2;
  timer.duty_resolution = LEDC_TIMER_12_BIT;
  timer.freq_hz = 50;
  timer.clk_cfg = LEDC_AUTO_CLK;
  if (ledc_timer_config(&timer) != ESP_OK) return false;
  ledc_channel_config_t channel = {};
  channel.gpio_num = RF_SERVO_GPIO;
  channel.speed_mode = LEDC_LOW_SPEED_MODE;
  channel.channel = LEDC_CHANNEL_4;
  channel.timer_sel = LEDC_TIMER_2;
  channel.duty = 0;  // No PWM pulse until a fresh command is accepted.
  return ledc_channel_config(&channel) == ESP_OK;
}

bool writeAngle(float angle) {
  float us = RF_SERVO_MIN_US + (RF_SERVO_MAX_US - RF_SERVO_MIN_US) * angle / 180.f;
  uint32_t duty = (uint32_t)lroundf(us * 4096.f / 20000.f);
  return ledc_set_duty(LEDC_LOW_SPEED_MODE, LEDC_CHANNEL_4, duty) == ESP_OK &&
         ledc_update_duty(LEDC_LOW_SPEED_MODE, LEDC_CHANNEL_4) == ESP_OK;
}

void initCamera() {
#if RF_CAMERA_PROFILE
  bool psram = psramFound();
  if (RF_RGB565 && !psram) {
    cameraInfo = "RGB565 requires enabled PSRAM in this profile";
    return;
  }
  camera_config_t c = {};
  c.ledc_channel = LEDC_CHANNEL_0; c.ledc_timer = LEDC_TIMER_0;
  c.pin_d0 = RF_CAM_D0; c.pin_d1 = RF_CAM_D1; c.pin_d2 = RF_CAM_D2; c.pin_d3 = RF_CAM_D3;
  c.pin_d4 = RF_CAM_D4; c.pin_d5 = RF_CAM_D5; c.pin_d6 = RF_CAM_D6; c.pin_d7 = RF_CAM_D7;
  c.pin_xclk = RF_CAM_XCLK; c.pin_pclk = RF_CAM_PCLK;
  c.pin_vsync = RF_CAM_VSYNC; c.pin_href = RF_CAM_HREF;
  c.pin_sccb_sda = RF_CAM_SDA; c.pin_sccb_scl = RF_CAM_SCL;
  c.pin_pwdn = RF_CAM_PWDN; c.pin_reset = RF_CAM_RESET;
  c.xclk_freq_hz = RF_XCLK_HZ;
  c.pixel_format = RF_RGB565 ? PIXFORMAT_RGB565 : PIXFORMAT_JPEG;
  c.frame_size = (!psram || RF_RGB565) ? FRAMESIZE_QVGA : FRAMESIZE_VGA;
  c.jpeg_quality = 12; c.fb_count = 1;
  c.fb_location = psram ? CAMERA_FB_IN_PSRAM : CAMERA_FB_IN_DRAM;
  c.grab_mode = CAMERA_GRAB_WHEN_EMPTY;
  esp_err_t err = esp_camera_init(&c);
  if (err != ESP_OK) {
    cameraInfo = "driver error 0x" + String((unsigned)err, HEX);
    return;
  }
  sensor_t *sensor = esp_camera_sensor_get();
  cameraReady = sensor != nullptr;
  if (cameraReady) {
    cameraInfo = String("PID=0x") + String(sensor->id.PID, HEX) + (RF_RGB565 ? " RGB565" : " JPEG");
  }
#endif
}

void snapshot() {
#if RF_CAMERA_PROFILE
  if (cameraReady) {
    // One framebuffer can already contain a pre-request frame; reacquire after returning it.
    camera_fb_t *stale = esp_camera_fb_get();
    if (!stale) { reply(503, "{\"error\":\"camera timeout\"}"); return; }
    esp_camera_fb_return(stale);
    camera_fb_t *fb = esp_camera_fb_get();
    if (!fb) { reply(503, "{\"error\":\"capture timeout\"}"); return; }
    uint8_t *encoded = nullptr;
    const uint8_t *bytes = fb->buf;
    size_t count = fb->len;
    bool ok = true;
    if (fb->format != PIXFORMAT_JPEG) {
      ok = frame2jpg(fb, 80, &encoded, &count);
      bytes = encoded;
    }
    if (ok && bytes && count) {
      server.sendHeader("Cache-Control", "no-store");
      server.sendHeader("X-ReFind-Boot", bootId);
      server.setContentLength(count);
      server.send(200, "image/jpeg", "");
      server.sendContent(reinterpret_cast<const char *>(bytes), count);
    } else {
      reply(503, "{\"error\":\"JPEG encode failed\"}");
    }
    free(encoded);
    esp_camera_fb_return(fb);
    return;
  }
#endif
  reply(503, "{\"error\":\"camera disabled or driver unavailable\"}");
}

void health() {
  String json = "{\"protocol\":1,\"boot_id\":\"" + bootId + "\",\"session\":\"" + sessionId + "\"";
  json += ",\"uptime_ms\":" + String(millis()) + ",\"chip\":\"" + String(ESP.getChipModel()) + "\"";
  json += ",\"flash_bytes\":" + String(ESP.getFlashChipSize()) + ",\"psram_bytes\":" + String(ESP.getPsramSize());
  json += ",\"camera\":\"" + cameraInfo + "\"";
  json += String(",\"servo_ready\":") + (servoReady ? "true" : "false");
  json += ",\"distance_cm\":" + (distanceCm < 0 ? String("null") : String(distanceCm, 1));
  json += ",\"proximity_event\":" + String(proximityEvent) + "}";
  reply(200, json);
}

void openSession() {
  if (!writable()) return;
  resetSession();
  sessionId = newId();
  reply(200, "{\"session\":\"" + sessionId + "\",\"boot_id\":\"" + bootId + "\"}");
}

bool uintArg(const char *key, uint32_t &value) {
  String s = server.arg(key);
  if (!s.length() || s.length() > 10) return false;
  for (size_t i = 0; i < s.length(); ++i) if (s[i] < '0' || s[i] > '9') return false;
  errno = 0;
  unsigned long n = strtoul(s.c_str(), nullptr, 10);
  if (errno == ERANGE) return false;
  value = n;
  return true;
}

void point() {
  if (!writable()) return;
  if (!sessionId.length() || server.arg("session") != sessionId) {
    reply(409, "{\"error\":\"expired session\"}"); return;
  }
  uint32_t seq = 0, deadline = 0;
  String zone = server.arg("zone"), rawAngle = server.arg("angle");
  char *end = nullptr;
  float angle = strtof(rawAngle.c_str(), &end);
  if (!uintArg("seq", seq) || seq == 0 || !uintArg("deadline_ms", deadline) ||
      !rawAngle.length() || !end || *end || !std::isfinite(angle) || angle < 0 || angle > 180 ||
      (zone != "left" && zone != "center" && zone != "right" && zone != "idle")) {
    reply(400, "{\"error\":\"invalid command\"}"); return;
  }
  Decision decision = commandDecision(millis(), deadline, seq, lastSeq, angle == lastAngle && zone == lastZone);
  if (decision == Decision::reject) {
    reply(409, "{\"error\":\"stale or conflicting command\"}"); return;
  }
  if (decision == Decision::apply) {
    if (!writeAngle(angle)) { reply(503, "{\"error\":\"PWM failed\"}"); return; }
    lastSeq = seq; lastAngle = angle; lastZone = zone;
    lastCommand = sessionId + "-" + String(seq);
  }
  reply(200, "{\"ok\":true,\"session\":\"" + sessionId + "\",\"boot_id\":\"" + bootId +
             "\",\"command_id\":\"" + lastCommand + "\"}");
}

void readSonar() {
  if (!sonarReady || millis() - lastPing < 250) return;
  lastPing = millis();
  digitalWrite(RF_TRIG_GPIO, HIGH); delayMicroseconds(10); digitalWrite(RF_TRIG_GPIO, LOW);
  unsigned long us = pulseIn(RF_ECHO_GPIO, HIGH, 20000);
  distanceCm = us ? us * 0.01715f : -1;
  if (distanceCm >= 0 && previousDistance >= 0 && fabsf(distanceCm - previousDistance) >= 12.f) {
    ++proximityEvent;
  }
  previousDistance = distanceCm;
}

void setup() {
  Serial.begin(115200);
  Serial.printf("\nReFind chip=%s rev=%u flash=%u PSRAM=%u bytes camera_profile=%d\n",
                ESP.getChipModel(), ESP.getChipRevision(), ESP.getFlashChipSize(), ESP.getPsramSize(), RF_CAMERA_PROFILE);
  if (validPins()) {
    initCamera();
    servoReady = initServo();
    sonarReady = RF_TRIG_GPIO >= 0;
    if (sonarReady) {
      pinMode(RF_TRIG_GPIO, OUTPUT); digitalWrite(RF_TRIG_GPIO, LOW); pinMode(RF_ECHO_GPIO, INPUT);
    }
  } else {
    cameraInfo = "pin conflict";
    Serial.println("GPIO conflict or invalid pin; outputs disabled");
  }
  Serial.printf("Camera: %s; PWM ready: %d\n", cameraInfo.c_str(), servoReady);
  const char *headers[] = {"X-ReFind-Token"};
  server.collectHeaders(headers, 1);
  server.on("/health", HTTP_GET, health);
  server.on("/snapshot", HTTP_GET, snapshot);
  server.on("/session", HTTP_POST, openSession);
  server.on("/point", HTTP_POST, point);
  if (strlen(RF_WIFI_SSID)) {
    WiFi.mode(WIFI_STA);
    WiFi.onEvent([](WiFiEvent_t event) {
      if (event == ARDUINO_EVENT_WIFI_STA_DISCONNECTED) lostWifi.store(true);
    });
    WiFi.setAutoReconnect(true);
    WiFi.begin(RF_WIFI_SSID, RF_WIFI_PASSWORD);
  } else {
    Serial.println("Set RF_WIFI_SSID in BoardLocal.h to start LAN service.");
  }
}

void loop() {
  bool connected = WiFi.status() == WL_CONNECTED;
  if (lostWifi.exchange(false) || (wasConnected && !connected)) {
    wasConnected = false;
    resetSession();
    server.stop();
  }
  if (!wasConnected && connected) {
    bootId = newId();  // Also rotate after Wi-Fi loss in the same power cycle.
    server.begin();
    wasConnected = true;
    Serial.printf("ReFind http://%s\n", WiFi.localIP().toString().c_str());
  }
  if (connected) server.handleClient();
  readSonar();
  delay(1);
}
