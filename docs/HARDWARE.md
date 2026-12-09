# ReFind 硬件与现场联调

## 先看原厂画面

照片中的正反面属于同一块 **Yahboom YB‑MEV04‑V1.1**。ESP32‑S3‑WROOM‑1U 在背面，镜头侧有 RHYX M21‑45 字样。先保留板载镜头和天线。照片不能确认裸板上有 USB‑C 或 PH2.0，先按下面的供电方式选择连接。亚博 WiFi Camera Lite 原厂固件支持 AP 和 STA。电脑连模块热点后打开 `http://192.168.4.1`，点击 Start Stream，移动一张纸检查画面是否确实更新。将 ReFind 图源设为 `http`，快照地址填 `http://192.168.4.1:81/stream`。初次取图无需改写固件。[亚博原厂操作](https://www.yahboom.net/study/ESP32-Lite/13683) · [视频流地址](https://www.yahboom.net/study/ESP32-Lite/13695)

要同时连接在线视觉模型，可将摄像板与电脑加入同一台有互联网的 2.4 GHz 路由器。原厂串口设置为 115200、8N1、无流控，发送命令时关闭自动换行。按官方教程写入 `sta_ssid:<网络名>`、`sta_pd:<密码>`、`wifi_mode:1`，查看每步返回值，用 `sta_ip` 查询分配地址，再将流地址的 IP 换成实测值。保留 AP 需配置模式 2。[原厂配置表](https://www.yahboom.net/study/ESP32-Lite/13683)

**裸板与通信底板的接法。** 若有原厂通信底板，将模块按接口方向安装在底板上，再用数据型 USB‑C 线连接电脑；原厂 PC 教程的 USB‑C 接法适用于具有该接口的组合。若只有裸板，先确认 PCB 丝印的 5V 与 GND 焊盘，使用稳定的 5 V 电源从该入口供电，GND 共地；勿将 5 V 接入 3V3 或信号焊盘。只为看出厂 Wi‑Fi 图像时无需 USB 串口。

要打印日志或下载固件，再接 **3.3 V 逻辑的 USB‑TTL**：适配器 RXD 接板上 TX0，适配器 TXD 接板上 RX0，适配器 GND 接板 GND。裸板已由外部电源供电时保留适配器 VCC 悬空。确认实物焊盘与原厂引脚图后接线，使用 UART0 时关闭 Arduino 的 USB CDC On Boot，日志走串口。在没有自动下载电路时，须按该板的 BOOT/复位说明进入下载模式。

## 核验结果

| 部件 | 当前依据 | 上机核验 |
| --- | --- | --- |
| 主控及板号 | 用户照片辨认出 ESP32‑S3‑WROOM‑1U、YB‑MEV04‑V1.1 | 查看 USB 串口和启动日志中的芯片与 flash 容量 |
| 传感器与内存 | Lite 产品规格列 OV2640、4 MB Flash、2 MB PSRAM，N4R2 对应 Quad SPI Flash 和 Quad SPI PSRAM | 读驱动返回的 sensor PID 和实际 JPEG，记录 flash_bytes 与 psram_bytes。镜头上的 RHYX 字样仅标识相机组件 |
| 相机板供电 | Lite 商品参数列 Type‑C / PH2.0，5 V DC、2 A 供电规格 | 套件接口与裸板焊盘分别核对，再按上文供电。2 A 是电源能力标注，未测本板工作电流 |
| 指针 | 用户照片可读 QTSTEAM S0090 ANALOG SERVO，三根线白、红、黑 | 取得这款的电压、线序、脉宽、堵转电流和机械范围说明。网上 CYS 同名 S0090 属于其他品牌 |
| 距离 | 用户描述 HC‑SR04 类型 | 按模块实物的型号、丝印和输出电平接线 |
| 当前主机 | 注册表列出的 COM3/4/5/6 均指向 Bluetooth Modem。原厂默认流地址在此次 Windows 运行环境返回 socket 10013 | 用本地电脑连接模块热点或路由器再打开流；记录实际串口、IP、驱动读数 |

[亚博规格图](https://cdn.shopify.com/s/files/1/0066/9686/1780/files/ESP32_WiFi_camera_pc_13.jpg?v=1795080062) · [产品页](https://www.yahboom.store/products/esp32-wifi-camera-lite-version) · [Espressif 模组手册](https://www.espressif.com/sites/default/files/documentation/esp32-s3-wroom-1_wroom-1u_datasheet_en.pdf)

同一厂商还发布了使用 GC2145 的 Lite 扩展示例，其相机捕获 YUV422，再编码为 JPEG，端口 80 提供 `/capture`，端口 81 提供 `/stream`。这也解释了为什么主机直接兼容原厂图传，换固件时还要读取实际传感器 PID 再选择像素格式。运行该扩展示例时可优先把 `--snapshot` 指向 `http://<相机IP>/capture`。[亚博扩展示例，第 2、13 节](https://www.yahboom.net/study/ESP32-Lite/20276)

## 同板运行与固件选择

| 接法 | 相机 | 控制 |
| --- | --- | --- |
| 单板成品 | 同一块 Yahboom S3，运行 ReFind 的 `/snapshot` | 同板 PWM 控 QTSTEAM，使用独立舵机电源；需核实本版引脚并通过试拍 |
| 保留原厂相机固件 | Yahboom 原厂 `:81/stream` | 如另有已知型号的 ESP32，以 profile 0 控指针 |
| 单板先测指针 | 电脑 USB 摄像头 | Yahboom S3 加载 profile 0，只启用已确认的空闲 PWM 引脚 |

出厂流和 ReFind 控制端属于不同固件。原厂流能供图，ReFind 的 `POST /point` 需本工程固件响应。同一块板只有一个正在运行的固件。替换前从官方教程的 Module firmware 留存原厂恢复包，确认 USB 上传端口。此次开发未刷写用户板。[原厂教程及恢复文件](https://www.yahboom.net/study/ESP32-Lite)

1. Arduino IDE 2 安装 Espressif Arduino‑ESP32 3.x，打开 `firmware/ReFindNode/ReFindNode.ino`。Yahboom 选择 **ESP32S3 Dev Module**。若核实 N4R2，选择 Flash Size 4MB、PSRAM **QSPI PSRAM**；通过原生 USB 监视串口可启用 USB CDC On Boot。
2. 同板试拍时复制 `firmware/Yahboom-MEV04.example.h` 为 `firmware/ReFindNode/BoardLocal.h`，填本地 2.4 GHz Wi‑Fi。仅控制时复制同目录 `BoardLocal.example.h`，设置 `RF_CAMERA_PROFILE=0`。源码默认不驱动相机、舵机和超声波。配置文件含局域网密码，应留在本机。
3. 板号相符后选 profile 3。此配置中，受到交叉佐证的 DVP 数据线与时钟如下。公开图纸的版本和论坛所列 PWDN 有冲突，因此 `RF_CAM_RESET`、`RF_CAM_PWDN` 默认留在 −1（驱动不操作）。若仅凭此配置无法获得合格快照，回到原厂流或 USB 方案，依据同版原理图/断电通断测量确认后才填这两项。profile 1 是另外一种经典 ESP32 AI‑Thinker，profile 2 可配置完整自定 DVP 总线。[亚博硬件原理图下载](https://drive.google.com/file/d/1G9Ryv7qQrm0DRjx1C3H0nTSsW2N-wcbe/view) · [MEV04 版号的社区资料，含冲突字段](https://forum.arduino.cc/t/which-pins-to-use-on-esp32-s3-camera-dev-board/1413479/16)

| 信号 | GPIO 候选 | 信号 | GPIO 候选 |
| --- | --- | --- | --- |
| SCCB SDA / SCL | 4 / 5 | XCLK / PCLK | 15 / 13 |
| VSYNC / HREF | 6 / 7 | D0 / D1 | 10 / 12 |
| D2 / D3 | 8 / 11 | D4 / D5 | 9 / 18 |
| D6 / D7 | 17 / 16 | RESET / PWDN | 仍待核对本板 |

官方附件名 `YB-MEV05.pdf`，页内标 `YB-MEV02-V1.0`，图中显示 RESET 47、PWDN 48。社区 MEV04 帖所列 GPIO25 在 ESP32‑S3 没有对应引脚。这两个来源无法确定用户 V1.1 的控制线。已有焊接 FPC 保持原装；上表用于配置固件。

4. 首次仅给相机板供电，按所选通信方式连接监视端。串口监视器 115200 打印芯片、flash、PSRAM、驱动 PID 和地址。`GET /health` 检查 `chip`、`flash_bytes`、`psram_bytes`、`camera`。`GET /snapshot` 获取并查看一张真实桌面 JPEG。默认 JPEG，PSRAM 激活时 VGA 单帧缓冲；其他情况下 JPEG 以 QVGA 起步。`RF_RGB565=1` 仅在实测传感器支持、PSRAM 可用时使用，驱动取 QVGA 并通过 frame2jpg 转码。每次快照丢弃已有缓冲，再取新帧，便于跟踪桌面移动。[Espressif 摄像头驱动](https://github.com/espressif/esp32-camera)
5. 拆下舵盘上的指针，给舵机按 QTSTEAM 规格独立供电。地线连接电源地、舵机地及 ESP GND。三线信号、正负极用厂家定义或随附适配板标注确认，按白信号、红正、黑地这一常见色序核对后再接。电源选型须能承受实测动作/堵转电流。保持舵机电流回路和细弱信号跳线分开。[舵机电源及共同接地](https://learn.adafruit.com/using-servos-with-circuitpython/hardware)
6. 针对已确认 N4R2 的 Lite，亚博例程给出 RX1=GPIO35、TX1=36、SCL=37、SDA=38。这四个板边信号可在自编固件中复用。确认板边丝印和接口空闲后，在候选单板配置设置 `RF_SERVO_GPIO=35`，接 **RX1 焊盘到舵机信号**。PSRAM 为 Octal 的其他 S3 模组对这些脚有不同限制。按实物数据填写 PWM 脉宽。舵机固定 50 Hz、LEDC 低速 timer 2 / channel 4，相机配置保留 timer 0 / channel 0；ESP32‑S3 的摄像头驱动还可使用 LCD_CAM 外设产生 XCLK。第一次仅用中位，逐步小角度移动；实测三个扇区与待机角，固定轻质指针，检查全程无卡死。ACK 表示 PWM 已写入，指针是否实际到位需目视核实。[亚博板边 GPIO 配置](https://www.yahboom.net/public/upload/upload-html/1763523992/Data%20reading.html) · [Espressif LEDC 定时器/通道](https://docs.espressif.com/projects/esp-idf/en/release-v5.5/esp32s3/api-reference/peripherals/ledc.html)
7. 选配 HC‑SR04 时，确认两个 GPIO 可用且未作总线。例：N4R2 且无 I²C 设备时，SCL(37) 可作 Trig，SDA(38) 可作 Echo 输入。典型 5 V 版本 Echo 需要降压，例用两个 10 kΩ 分压：Echo → 10 kΩ → ESP 输入，输入再经 10 kΩ 接地。确认触发电平、电源及四针次序。固件每 ≥250 ms 测一次，回声超时 20 ms，距离变化达到 12 cm 时递增 `proximity_event`。距离仅触发提示。[HC‑SR04 实物接口和电平](https://learn.adafruit.com/ultrasonic-sonar-distance-sensors/pinouts)

## 编译记录

本机 Arduino CLI 1.5.1 找到 Espressif 板包 3.3.10-cn，实际选择 ESP32-S3、4 MB flash、QSPI PSRAM。当前 Windows 运行环境启动 Xtensa 编译器时返回 Illegal System DLL Relocation，未生成可刷写的整板应用。随后用 Clang 18 和该 ESP32-S3 板包的真实 Arduino、摄像头、网络及 LEDC 头文件检查了完整 sketch 的 C++ 语法和 API，另用本机 GCC 运行固件的命令门控测试；上述检查均不包含 Xtensa 链接或设备启动。

可在自己的 Arduino IDE 完成验证/上传；CLI 已配置 esp32 板包时，从项目根目录运行下列编译命令。使用外部 USB-TTL 通信时保持 CDCOnBoot=default；通过原生 USB CDC 的组合按实物选项调整。

```powershell
arduino-cli compile --fqbn esp32:esp32:esp32s3:FlashSize=4M,PSRAM=enabled,CDCOnBoot=default firmware/ReFindNode
```

## 指令与验收

主机轮询 `GET /health`。控制板与主机通过 `POST /session` 建立会话；可在两端配置同一控制 token。`POST /point` 使用表单，含启动/连接标识、会话、序号、区域、角度和按板端 uptime 计算的截止时间。失效或冲突返回错误，重复的同一有效指令仅回 ACK。板重启、Wi‑Fi 重连或会话改变后废弃旧命令。主机超时后仅报告“未获确认”，不会补发；用户重新查询后发起新动作。此次本地回环 HTTP 测试覆盖掉线恢复、失配 ACK、响应超时、重复抑制、重启和发送前场景失效。

开启本工程固件后，项目 Python 可在现场记录同板取图与命令的耗时。第一行仅取图；第二行角度请先替换为实测安全值。仅用电脑 USB 相机时加 `--usb` 跳过板端取图。脚本依次取图并在相邻动作之间检查错误，软件 ACK 无法测量机械角度。

```powershell
python firmware/probe_node.py http://192.168.1.80 --count 20 --csv snapshot-run.csv
python firmware/probe_node.py http://192.168.1.80 --angles 75 90 105 --count 30 --csv simultaneous-run.csv
```

在标定页面手工触发左、中、右和待机各一次，记录命令编号、实际落点、供电方式和照片。运行同板采样期间遮挡/移动一件物品，比较证据帧、时间、区域是否更新。断开 Wi‑Fi 并恢复，确认板子未重启或重启已产生新标识，指针不补发旧动作。保留真实记录的成功数、延迟、故障次数与现场视频；当前没有物理识别率、到位角误差、舵机电流或机械到位时间。
