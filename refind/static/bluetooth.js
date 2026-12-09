(() => {
  const connectionStatus = document.getElementById("bt-connection-status");
  const motionGate = document.getElementById("bt-motion-gate");
  const commandResult = document.getElementById("bt-command-result");
  const stopButton = document.getElementById("bt-stop");
  const directionButtons = [...document.querySelectorAll(".bluetooth-pad [data-direction]")];
  const peripheralButtons = [...document.querySelectorAll("[data-peripheral]")];
  const directionLabels = { forward: "前进", backward: "后退", left: "左转", right: "右转" };
  const peripheralLabels = { Y: "待机黄灯", W: "工作蓝灯", F: "找到红灯与提示音", M: "静音", T: "测试提示音" };
  const feedbackLabels = { STANDBY: "待机 · 黄灯", WORKING: "工作 · 蓝灯", FOUND: "找到 · 红灯" };
  const rangeLabels = { NO_ECHO: "无回波", OUT_OF_RANGE: "超出量程" };
  let status;
  let statusError = false;
  let reading = false;
  let moving = false;
  let stopping = false;
  let settingPeripheral = false;
  let commandVersion = 0;

  function setText(id, text) {
    const element = document.getElementById(id);
    if (element.textContent !== text) element.textContent = text;
  }

  function renderControls() {
    for (const button of directionButtons) {
      button.disabled = !status?.ready || moving || stopping || settingPeripheral;
      button.setAttribute("aria-disabled", String(button.disabled));
    }
    stopButton.disabled = !status?.can_stop || stopping;
    for (const button of peripheralButtons) {
      button.disabled = !status?.online || status.transport !== "bluetooth" || !status.peripherals_ready || settingPeripheral || moving || stopping;
    }
  }

  function renderStatus() {
    const transport = status?.transport;
    const bluetooth = transport === "bluetooth";
    const online = status?.online === true;
    const lock = status?.lock_state;
    const linkLabel = bluetooth ? (/^COM\d+$/i.test(status?.port ?? "") ? "蓝牙串口" : "蓝牙 BLE") : transport === "usb" ? "USB 串口" : "未配置";
    let badge = "读取连接中";
    let tone = "neutral";
    let gate = "正在读取轮组状态。";

    if (statusError) {
      badge = "状态读取失败";
      tone = "alert";
      gate = "无法读取工作台状态，正在重试。";
    } else if (status) {
      badge = online ? `${linkLabel}在线` : bluetooth ? "蓝牙未连接" : "蓝牙未启用";
      tone = bluetooth && online ? "valid" : "neutral";
      if (!bluetooth) {
        gate = transport === "usb" ? "当前使用 USB 串口。请切换到蓝牙串口后再试车。" : "请先以蓝牙串口模式启动 ReFind。";
      } else if (!online) {
        gate = "等待 QT2595 与 QTSTEAM 连接。";
      } else if (lock === "LOCKED") {
        gate = "固件报告轮组已锁定，方向键不可用。";
        tone = "past";
      } else if (status.ready) {
        gate = "QTSTEAM 已就绪，可以发送单次运动指令。";
      } else {
        gate = "等待固件确认轮组已就绪。";
      }
    }

    setText(connectionStatus.id, badge);
    connectionStatus.className = `badge ${tone}`;
    setText(motionGate.id, gate);
    motionGate.dataset.ready = String(status?.ready === true);
    setText("bt-transport", linkLabel);
    setText("bt-serial", status?.port && status?.baud ? `${status.port} / ${status.baud}` : "—");
    setText("bt-lock-state", lock === "LOCKED" ? "已锁定" : lock === "ARMED" ? "已就绪" : "—");
    const range = online && status.ultrasonic_state === "OK" && Number.isFinite(status.distance_cm)
      ? `${status.distance_cm.toFixed(1)} cm`
      : online ? rangeLabels[status.ultrasonic_state] ?? "—" : "—";
    setText("bt-range", range);
    setText("bt-firmware", status?.firmware || "—");
    setText("bt-feedback", online ? feedbackLabels[status.feedback_state] ?? "等待读取" : "未连接");
    setText("bt-speaker", online && status?.peripherals_ready ? status.speaker ? "正在播放" : "静音 / 空闲" : "—");
    setText("bt-sonar-sequence", online && Number.isInteger(status?.sonar_sequence) ? String(status.sonar_sequence) : "—");
    setText("bt-peripheral-help", !online ? "连接 QT2595 后可控制灯与扬声器。" : !status?.peripherals_ready ? "当前固件尚未确认外设支持，请检查固件版本。" : "红灯 OUT4/D9 · 黄灯 OUT5/D10 · 蓝灯 OUT6/D8 · 扬声器 D7。手动灯状态保持约 10 秒后恢复自动指示。");
    const deviceDetail = document.getElementById("bt-device-detail");
    const rawDetail = typeof status?.detail === "string" ? status.detail : "";
    const portMissing = !online && status?.port && rawDetail.includes("FileNotFoundError");
    setText(deviceDetail.id, portMissing ? `Windows 当前未检测到 ${status.port}。` : rawDetail);
    deviceDetail.title = portMissing ? rawDetail : "";
    renderControls();
  }

  async function request(path, body) {
    const post = path !== "status";
    const response = await fetch(`/api/bluetooth/${path}`, {
      method: post ? "POST" : "GET",
      cache: "no-store",
      signal: AbortSignal.timeout(post ? 7000 : 3500),
      headers: body ? { "Content-Type": "application/json" } : undefined,
      body: body ? JSON.stringify(body) : undefined,
    });
    const payload = await response.json();
    if (!response.ok || payload.ok === false) {
      throw new Error(typeof payload.detail === "string" ? payload.detail : "操作失败，请检查 QTSTEAM 连接。");
    }
    return payload;
  }

  async function refreshStatus() {
    if (reading) return;
    reading = true;
    try {
      status = await request("status");
      statusError = false;
    } catch {
      status = undefined;
      statusError = true;
    } finally {
      reading = false;
      renderStatus();
    }
  }

  async function sendCommand(direction) {
    if (direction ? !status?.ready || moving || stopping || settingPeripheral : !status?.can_stop || stopping) return;
    const version = ++commandVersion;
    const label = direction ? directionLabels[direction] : "停车";
    if (direction) moving = true;
    else stopping = true;
    commandResult.dataset.tone = "pending";
    commandResult.textContent = `正在发送${label}指令…`;
    renderControls();

    try {
      const result = await request(direction ? "move" : "stop", direction ? { direction } : undefined);
      if (version === commandVersion) {
        commandResult.dataset.tone = "success";
        commandResult.textContent = `${label} · ${result.detail || "已收到固件回执"}`;
      }
    } catch (error) {
      if (version === commandVersion) {
        commandResult.dataset.tone = "error";
        const detail = error.name === "TimeoutError" || error instanceof TypeError
          ? "通信中断，未能确认指令结果。"
          : error.message;
        commandResult.textContent = `${label} · ${detail}`;
      }
    } finally {
      if (direction) moving = false;
      else stopping = false;
      renderControls();
      void refreshStatus();
    }
  }

  async function sendPeripheral(command) {
    if (!status?.online || status.transport !== "bluetooth" || !status.peripherals_ready || settingPeripheral || moving || stopping) return;
    const version = ++commandVersion;
    const label = peripheralLabels[command];
    settingPeripheral = true;
    commandResult.dataset.tone = "pending";
    commandResult.textContent = `正在设置${label}…`;
    renderControls();
    try {
      const result = await request("peripheral", { command });
      if (version === commandVersion) {
        commandResult.dataset.tone = "success";
        commandResult.textContent = `${label} · ${result.detail || "已收到固件回执"}`;
      }
    } catch (error) {
      if (version === commandVersion) {
        commandResult.dataset.tone = "error";
        commandResult.textContent = `${label} · ${error.name === "TimeoutError" || error instanceof TypeError ? "通信中断，未能确认指令结果。" : error.message}`;
      }
    } finally {
      settingPeripheral = false;
      renderControls();
      void refreshStatus();
    }
  }

  for (const button of [...directionButtons, stopButton]) {
    button.addEventListener("click", () => void sendCommand(button.dataset.direction));
    button.addEventListener("keydown", event => {
      if (event.repeat && (event.key === "Enter" || event.key === " ")) event.preventDefault();
    });
  }
  for (const button of peripheralButtons) {
    button.addEventListener("click", () => void sendPeripheral(button.dataset.peripheral));
  }
  document.addEventListener("keydown", event => {
    if (event.repeat || event.isComposing || event.ctrlKey || event.altKey || event.metaKey || document.hidden) return;
    if (event.target instanceof Element && event.target.closest("input, textarea, select, [contenteditable], form, dialog[open]")) return;
    const direction = { "1": "forward", "2": "backward", "3": "left", "4": "right" }[event.key];
    if (!direction && event.key !== "0") return;
    event.preventDefault();
    void sendCommand(direction);
  });
  void refreshStatus();
  setInterval(refreshStatus, 1000);
})();
