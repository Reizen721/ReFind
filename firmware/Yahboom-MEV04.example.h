// Copy this file to ReFindNode/BoardLocal.h after verifying the board.
#pragma once
#define RF_WIFI_SSID ""
#define RF_WIFI_PASSWORD ""
#define RF_CONTROL_TOKEN ""
#define RF_CAMERA_PROFILE 3
#define RF_CAM_RESET -1          // No drive pending exact board verification.
#define RF_CAM_PWDN -1
#define RF_RGB565 0              // First trial is native JPEG with the expected OV2640.
#define RF_SERVO_GPIO -1         // Set 35 only on the confirmed spare RX1 pad of the N4R2 Lite.
#define RF_SERVO_MIN_US 1000     // Replace with actual servo data and mechanical limits.
#define RF_SERVO_MAX_US 2000
#define RF_TRIG_GPIO -1
#define RF_ECHO_GPIO -1
