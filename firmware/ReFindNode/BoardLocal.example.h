#pragma once
#define RF_WIFI_SSID ""
#define RF_WIFI_PASSWORD ""
#define RF_CONTROL_TOKEN ""  // Optional shared token for POST /session and /point.
#define RF_CAMERA_PROFILE 0
#define RF_SERVO_GPIO -1
#define RF_SERVO_MIN_US 1000
#define RF_SERVO_MAX_US 2000
#define RF_TRIG_GPIO -1
#define RF_ECHO_GPIO -1
#define RF_RGB565 0             // 0 = sensor JPEG, 1 = RGB565 -> JPEG (requires PSRAM)
#define RF_XCLK_HZ 20000000     // Use the sensor/board's supported clock.
// For profile 2, define every RF_CAM_{PWDN,RESET,XCLK,SDA,SCL,D0,D1,D2,D3,
// D4,D5,D6,D7,VSYNC,HREF,PCLK} using the board schematic. Set absent PWDN/
// RESET to -1. UART/MIPI/USB cameras need their own adapter.
