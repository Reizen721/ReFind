#pragma once

// Copy BoardLocal.example.h to BoardLocal.h to enable a verified installation.
#if __has_include("BoardLocal.h")
#include "BoardLocal.h"
#endif

#ifndef RF_WIFI_SSID
#define RF_WIFI_SSID ""
#define RF_WIFI_PASSWORD ""
#endif
#ifndef RF_CONTROL_TOKEN
#define RF_CONTROL_TOKEN ""
#endif

// 0 = probe/control only, 1 = original AI Thinker ESP32-CAM, 2 = custom DVP,
// 3 = Yahboom ESP32-S3 WiFi Camera Lite candidate (see docs/HARDWARE.md).
#ifndef RF_CAMERA_PROFILE
#define RF_CAMERA_PROFILE 0
#endif
#if RF_CAMERA_PROFILE == 1
#if !CONFIG_IDF_TARGET_ESP32
#error Select the original ESP32 target for the AI Thinker ESP32-CAM pin map
#endif
#define RF_CAM_PWDN 32
#define RF_CAM_RESET -1
#define RF_CAM_XCLK 0
#define RF_CAM_SDA 26
#define RF_CAM_SCL 27
#define RF_CAM_D0 5
#define RF_CAM_D1 18
#define RF_CAM_D2 19
#define RF_CAM_D3 21
#define RF_CAM_D4 36
#define RF_CAM_D5 39
#define RF_CAM_D6 34
#define RF_CAM_D7 35
#define RF_CAM_VSYNC 25
#define RF_CAM_HREF 23
#define RF_CAM_PCLK 22
#elif RF_CAMERA_PROFILE == 3
#if !CONFIG_IDF_TARGET_ESP32S3
#error Yahboom WiFi Camera Lite requires the ESP32-S3 target
#endif
// Cross-checked DVP bus. The public drawing's revision differs from MEV04 V1.1.
// Until the two optional reset/power-down lines are verified, leave them undriven.
#ifndef RF_CAM_PWDN
#define RF_CAM_PWDN -1
#endif
#ifndef RF_CAM_RESET
#define RF_CAM_RESET -1
#endif
#define RF_CAM_XCLK 15
#define RF_CAM_SDA 4
#define RF_CAM_SCL 5
#define RF_CAM_D0 10
#define RF_CAM_D1 12
#define RF_CAM_D2 8
#define RF_CAM_D3 11
#define RF_CAM_D4 9
#define RF_CAM_D5 18
#define RF_CAM_D6 17
#define RF_CAM_D7 16
#define RF_CAM_VSYNC 6
#define RF_CAM_HREF 7
#define RF_CAM_PCLK 13
#elif RF_CAMERA_PROFILE != 0 && RF_CAMERA_PROFILE != 2
#error Unknown camera profile
#endif
#ifndef RF_RGB565
#define RF_RGB565 0
#endif
#ifndef RF_XCLK_HZ
#define RF_XCLK_HZ 20000000
#endif
#ifndef RF_SERVO_GPIO
#define RF_SERVO_GPIO -1
#endif
#ifndef RF_SERVO_MIN_US
#define RF_SERVO_MIN_US 1000
#define RF_SERVO_MAX_US 2000
#endif
#ifndef RF_TRIG_GPIO
#define RF_TRIG_GPIO -1
#define RF_ECHO_GPIO -1
#endif
static_assert(RF_SERVO_MIN_US > 0 && RF_SERVO_MIN_US < RF_SERVO_MAX_US && RF_SERVO_MAX_US < 20000,
              "Invalid servo pulse width");
static_assert((RF_TRIG_GPIO < 0) == (RF_ECHO_GPIO < 0), "Configure both ultrasonic GPIOs");
