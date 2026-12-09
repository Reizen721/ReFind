"use strict";
(() => {
  const $ = id => document.getElementById(id);
  const state = {map: null, dirty: false, boundaryMode: false, closed: true, point: null, status: null, observation: null, observationUntil: 0, busy: false, lease: null, nativeConnected: false, handover: false, frameUrl: null, photoUrl: null, frameId: null, lastFrameAt: 0, nativeState: null, telemetryBusy: false, calibrationSession: null, calibrationJob: null, calibrationPolling: false, calibrationPermits: new Set(), calibrationExecuting: false, calibrationDrainUntil: 0, calibrationTerminalSession: null, turnSession: null, turnJob: null, geometry: null, geometryTable: null, autoJob: null, autoPolling: false};
  const bridge = window.webkit?.messageHandlers?.refindBLE;
  let surfaceSurvey;
  let paired = false, checkingSession = false, serviceOnline = false, ownSearch = null;
  const localHost = ["127.0.0.1", "localhost", "[::1]"].includes(location.hostname);
  document.querySelectorAll("[data-local-only]").forEach(link => { link.hidden = !localHost; });
  const views = {
    search: ["六组环扫寻物", "先观察车头前方，再逐组左转寻找。对准目标后前进，前方达到 15 cm 时停车。"],
    map: ["桌面地图", "选择桌面，沿四条边记录桌角，再查看覆盖路线。"],
    tools: ["手动与标定", "查看硬件回执，手动调整车头，测量当前桌面的短步速度和转角。"]
  };
  function selectView() {
    const anchor = location.hash.slice(1);
    const target = document.getElementById(anchor);
    const view = anchor === "drive-title" ? "tools" : target?.closest("[data-views]")?.dataset.views.split(" ")[0] || "search";
    for (const section of document.querySelectorAll("[data-views]")) section.hidden = !section.dataset.views.split(" ").includes(view);
    for (const link of document.querySelectorAll("[data-view-link]")) {
      if (link.dataset.viewLink === view) link.setAttribute("aria-current", "page");
      else link.removeAttribute("aria-current");
    }
    document.querySelector(".control-workspace").dataset.currentView = view;
    [$("view-title").textContent, $("view-description").textContent] = views[view];
    document.title = "ReFind · " + views[view][0];
    if (["drive-title", "surface-title", "search"].includes(anchor)) window.scrollTo(0, 0);
    else if (target) target.scrollIntoView({block:"start"});
  }
  selectView();
  window.addEventListener("hashchange", selectView);
  const pending = new Map();
  const localLog = [];
  let sequence = 0, polling = false, lastMapPoll = 0, frameBusy = false, observationEpoch = 0;
  const table = () => state.map?.tables?.find(t => t.id === state.map.active_table_id);
  const terminal = job => ["completed", "failed", "cancelled", "confirmed", "invalidated"].includes(job?.phase);
  const speedRunning = () => !!state.calibrationSession && !terminal(state.calibrationJob);
  const speedLocked = () => speedRunning() || state.calibrationExecuting || performance.now() < state.calibrationDrainUntil;
  const turnRunning = () => !!state.turnSession && !terminal(state.turnJob);
  const autoRunning = () => state.autoJob?.active === true;
  const imagesPaused = () => state.status?.camera?.paused === true || (autoRunning() && state.autoJob?.phase === "cruising");
  const rangeCm = hw => Number.isFinite(hw?.distance_mm) ? hw.distance_mm / 10 : hw?.distance_cm;
  const message = (text, error = false) => { $("page-message").textContent = text; $("page-message").dataset.error = String(error); };
  const invalidateObservation = () => { observationEpoch++; if (state.observation) { $("observation-title").textContent = "观察结果已失效"; $("observation-meta").textContent = "请重新观察后再确认短步。"; } state.observation = null; state.observationUntil = 0; $("path-confirmed").checked = false; sync(); };

  async function api(path, body, method = body === undefined ? "GET" : "POST") {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), path.includes("observe") ? 65000 : path.includes("calibration/status") || path.includes("auto-search/status") ? 2800 : 12000);
    const headers = {"X-ReFind-iPad": "1"};
    if (body !== undefined && !(body instanceof FormData)) headers["Content-Type"] = "application/json";
    try {
      const response = await fetch(path, {method, headers, body: body === undefined ? undefined : body instanceof FormData ? body : JSON.stringify(body), signal: controller.signal, cache: "no-store"});
      const data = await response.json().catch(() => ({}));
      if (!localHost && response.status === 403 && path === "/api/status") {
        paired = false;
        throw new Error("配对已失效，请用 Windows 本次启动时打印的链接重新打开工作台。");
      }
      if (!response.ok || data.ok === false) throw new Error(typeof data.detail === "string" ? data.detail : data.error || data.reason || `请求失败（${response.status}）`);
      return data;
    } catch (error) {
      if (error.name === "AbortError") throw new Error("工作台响应超时，请检查连接。");
      if (error instanceof TypeError) throw new Error("无法连接工作台，请检查网络和 Windows 服务。");
      throw error;
    } finally { clearTimeout(timer); }
  }

  function nativeCall(action, command) {
    if (!bridge) return Promise.reject(new Error("此页面通过 Windows 蓝牙控制"));
    const id = `control-${Date.now()}-${++sequence}`;
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => { pending.delete(id); reject(new Error("iPad 蓝牙回执超时；请先停车并检查连接")); }, action === "connect" ? 14000 : 7000);
      pending.set(id, {resolve, reject, timer});
      try { bridge.postMessage({id, action, ...(command ? {command} : {})}); }
      catch (error) { clearTimeout(timer); pending.delete(id); reject(error); }
    });
  }

  async function publishTelemetry(raw) {
    if (!state.lease || !raw || state.telemetryBusy) return;
    const keys = ["firmware", "protocol_version", "slow_step", "step_timing", "mode", "command", "moving", "ultrasonic_state", "distance_mm", "distance_cm", "sonar_sequence", "proximity_event", "sample_age_ms", "speaker", "settle_ms", "view_ready", "motion_epoch", "settle_remaining_ms", "continuous_forward", "cruise_id", "cruise_state", "connected", "telemetry_age_s"];
    const source = raw.telemetry || raw;
    const cleaned = Object.fromEntries(keys.filter(key => source[key] !== undefined).map(key => [key, source[key]]));
    if (!cleaned.firmware) return;
    const connected = raw.connected ?? source.connected;
    const age = raw.telemetry_age_s ?? source.telemetry_age_s;
    if (typeof connected !== "boolean" || typeof age !== "number" || !Number.isFinite(age) || age < 0 || age > 3.5) {
      message("蓝牙源状态缺少有效连接状态或源时间已过期，未上传为新状态。", true);
      return;
    }
    cleaned.connected = connected;
    cleaned.telemetry_age_s = age;
    state.telemetryBusy = true;
    try { await api("/api/teach/telemetry", {lease_id: state.lease, state: cleaned}); }
    catch (error) { message(error.message, true); }
    finally { state.telemetryBusy = false; }
  }

  window.addEventListener("refind-ble", event => {
    const detail = event.detail || {};
    if (detail.state) { state.nativeState = detail.state; publishTelemetry(detail.state); }
    if (typeof detail.connected === "boolean") {
      const wasConnected = state.nativeConnected;
      state.nativeConnected = detail.connected;
      if (wasConnected && !detail.connected && state.lease && !state.handover) { cancelCalibration("蓝牙连接已断开"); returnToServer(true); }
    }
    if (detail.id && pending.has(detail.id) && detail.kind !== "telemetry") {
      const job = pending.get(detail.id); pending.delete(detail.id); clearTimeout(job.timer);
      if (detail.ok === false) { const error = new Error(detail.error || "iPad 蓝牙操作失败"); error.ack = detail.ack; error.done = detail.done; job.reject(error); } else job.resolve(detail);
    }
    syncHardware(); sync();
  });

  async function executeResult(result) {
    if (!result.external_command) return result;
    if (!bridge || !state.nativeConnected || result.lease_id !== state.lease) throw new Error("iPad 蓝牙控制权已变化，请重新连接");
    let reply, reported = false;
    try {
      reply = await nativeCall("command", result.external_command);
      reported = true;
      const receipt = await api("/api/teach/ack", {permit_id: result.permit_id, lease_id: result.lease_id, ack: reply.ack || "", ...(reply.done ? {done: reply.done} : {}), ...(reply.step ? {step: reply.step} : {})});
      if (!reply.ack?.startsWith("ACK ")) throw new Error(reply.ack || "没有收到匹配的硬件回执");
      return receipt;
    } catch (error) {
      if (!reported) await api("/api/teach/ack", {permit_id: result.permit_id, lease_id: result.lease_id, ack: error.ack || "UNKNOWN", ...(error.done ? {done: error.done} : {})}).catch(() => {});
      try { await nativeCall("command", "0"); } catch (_) { /* Best effort stop after an unknown result. */ }
      throw error;
    }
  }

  async function stop() {
    invalidateObservation();
    cancelCalibration("已请求停车"); cancelTurn("已请求停车");
    message("正在发送停车指令…");
    if (bridge && state.nativeConnected) nativeCall("command", "0").catch(() => {});
    try { await executeResult(await api("/api/teach/stop", {})); addLog("已请求停车；请以实车与硬件回执为准"); message("停车指令已处理"); }
    catch (error) { message(`停车回执未确认：${error.message}`, true); }
    poll(true); pollAutoSearch();
  }

  async function returnToServer(disconnected = false) {
    if (state.handover) return;
    state.handover = true;
    try {
      if (bridge && (state.nativeConnected || state.lease)) { try { await nativeCall("command", "0"); } catch (_) {} try { await nativeCall("disconnect"); } catch (_) {} }
      await api("/api/teach/stop", {}).catch(() => {});
      await api("/api/teach/transport", {owner: "server"});
      state.lease = null; state.nativeConnected = false;
      invalidateObservation(); message(disconnected ? "iPad 蓝牙已断开，已请求停车并归还 Windows 控制" : "已归还 Windows 蓝牙控制");
    } catch (error) { message(error.message, true); }
    finally { state.handover = false; poll(true); sync(); }
  }

  function addLog(text) { localLog.unshift({text, at: new Date().toISOString()}); localLog.splice(20); renderLog(); }
  function renderLog() {
    const root = $("motion-log"); root.replaceChildren();
    const entries = [...localLog, ...(state.map?.motion_log || []).slice().reverse()];
    if (!entries.length) { const li = document.createElement("li"); li.className = "empty-text"; li.textContent = "尚无本次操作记录"; root.append(li); }
    entries.slice(0, 40).forEach(entry => { const li = document.createElement("li"); const text = document.createElement("span"); text.textContent = entry.text || [entry.label || entry.action || entry.direction || entry.command || entry.type || "人工操作", entry.ack || entry.detail || ""].filter(Boolean).join(" · "); const time = document.createElement("time"); const date = new Date(entry.at || entry.created_at || entry.timestamp || ""); time.textContent = Number.isFinite(date.getTime()) ? date.toLocaleTimeString("zh-CN", {hour: "2-digit", minute: "2-digit", second: "2-digit"}) : ""; li.append(text, time); root.append(li); });
  }

  function drawMap() {
    const root = $("map-shapes"); root.replaceChildren();
    const points = table()?.boundary || table()?.layout?.boundary || [];
    const svg = (name, attributes) => { const node = document.createElementNS("http://www.w3.org/2000/svg", name); Object.entries(attributes).forEach(([key, value]) => node.setAttribute(key, value)); root.append(node); return node; };
    if (points.length) svg(state.closed && points.length >= 3 ? "polygon" : "polyline", {points: points.map(p => `${p[0] * 600},${p[1] * 400}`).join(" "), fill: state.closed && points.length >= 3 ? "#d9e4c8" : "none", stroke: "#536f40", "stroke-width": "2", "stroke-dasharray": "7 5"});
    points.forEach((p, index) => { svg("circle", {cx: p[0] * 600, cy: p[1] * 400, r: 5, fill: "#536f40"}); const label = svg("text", {x: p[0] * 600 + 9, y: p[1] * 400 - 8, fill: "#344c2a", "font-size": 13}); label.textContent = index + 1; });
    if (state.point) { svg("circle", {cx: state.point[0] * 600, cy: state.point[1] * 400, r: 9, fill: "none", stroke: "#a75a2b", "stroke-width": "2"}); const label = svg("text", {x: Math.min(500, state.point[0] * 600 + 14), y: Math.max(23, state.point[1] * 400 - 13), fill: "#80451f", "font-size": 13}); label.textContent = "手选参考点"; }
    $("map-help").textContent = !table() ? "先创建桌面。边界和手选点都不会改变小车位置。" : state.boundaryMode ? `依次点选边界参考点，当前 ${points.length} 点；至少三点后闭合并保存。` : state.point ? `手选参考点 (${state.point.map(v => v.toFixed(2)).join(", ")})，不是小车位置。可控制短步并保存当前照片。` : "点选一个人工参考点，或开始标边界。图上没有实时小车位置。";
    $("boundary-mode").setAttribute("aria-pressed", String(state.boundaryMode)); $("reference-mode").setAttribute("aria-pressed", String(!state.boundaryMode));
  }

  function renderMap() {
    const select = $("table-select"); select.replaceChildren();
    if (!state.map?.tables?.length) { const option = document.createElement("option"); option.value = ""; option.textContent = "尚未创建桌面"; select.append(option); }
    for (const item of state.map?.tables || []) { const option = document.createElement("option"); option.value = item.id; option.textContent = item.name; select.append(option); }
    select.value = state.map?.active_table_id || ""; $("table-name").value = table()?.name || "";
    drawMap(); renderCheckpoints(); renderLog(); syncHardware(); renderCalibration(); sync();
    if (table() && state.geometryTable !== table().id) loadGeometry();
  }

  function renderCheckpoints() {
    const root = $("checkpoints"); root.replaceChildren();
    const rows = table()?.checkpoints || [];
    if (!rows.length) { const p = document.createElement("p"); p.className = "empty-text"; p.textContent = "还没有照片标记"; root.append(p); }
    for (const row of rows) { const card = document.createElement("article"); card.className = "checkpoint"; if (row.image_url) { const image = document.createElement("img"); image.src = row.image_url; image.alt = row.label || "保存的视角"; image.loading = "lazy"; card.append(image); } const button = document.createElement("button"); button.type = "button"; const title = document.createElement("span"); title.textContent = row.label || "照片标记"; const detail = document.createElement("small"); detail.textContent = row.kind === "boundary_reference" ? "边界参考 · 无定位" : "保存的视角 · 无定位"; button.append(title, detail); button.addEventListener("click", () => task(async () => { await api("/api/teach/select", {table_id: table().id, checkpoint_id: row.id}); message(`已选择参考照片：${row.label}。没有自动移动车轮。`); })); card.append(button); root.append(card); }
  }

  function syncHardware() {
    const transport = state.map?.transport;
    const hardware = transport?.owner === "ipad" ? (state.nativeState?.telemetry || state.nativeState || transport.state || {}) : state.status?.actuator || {};
    const connected = serviceOnline && (transport?.owner === "ipad" ? state.nativeConnected : hardware.online);
    $("hardware-state").textContent = connected ? "硬件反馈在线" : "硬件尚未就绪";
    $("hardware-state").className = `badge ${connected ? "valid" : "neutral"}`;
    const cm = rangeCm(hardware);
    const validRange = connected && hardware.ultrasonic_state === "OK" && Number.isFinite(cm);
    const rangeText = validRange ? `超声波：${cm.toFixed(1)} cm` : `超声波：${({NO_ECHO: "无回波", WAITING: "等待测量", OUT_OF_RANGE: "超出范围"})[hardware.ultrasonic_state] || "无有效读数"}`;
    const rangeFresh = Number.isInteger(hardware.sample_age_ms) && hardware.sample_age_ms >= 0 && hardware.sample_age_ms <= 350;
    const cameraOnline = serviceOnline && state.status?.camera?.online;
    $("summary-robot").textContent = connected ? "已连接" : serviceOnline ? "未连接" : "未知";
    $("summary-robot").dataset.tone = connected ? "good" : "warning";
    $("summary-camera").textContent = !serviceOnline ? "未知" : imagesPaused() ? "接近中暂停" : cameraOnline ? "在线" : "离线";
    $("summary-camera").dataset.tone = cameraOnline && !imagesPaused() ? "good" : "warning";
    $("summary-range").textContent = validRange && rangeFresh ? cm.toFixed(1) + " cm" : "暂无读数";
    const forwardReason = !validRange ? "无有效测距" : !rangeFresh ? "测距已过期" : cm <= 15 ? "距离已到 15 cm 停车线" : "";
    $("sonar-state").textContent = `${rangeText} · ${forwardReason ? `前进已阻止：${forwardReason}` : "满足前进测距条件"}`;
    const remaining = Number.isInteger(hardware.settle_remaining_ms) ? hardware.settle_remaining_ms : null;
    $("hardware-sync-state").textContent = !connected ? "软件同步：等待硬件连接" : typeof hardware.view_ready !== "boolean" ? "软件同步：等待 FW11 同步反馈" : imagesPaused() ? "持续接近期间暂停图像接收与识别，超声波和蓝牙反馈继续更新" : hardware.view_ready ? `软件同步：板端停稳，等待新帧 · 运动代次 ${hardware.motion_epoch ?? "—"}` : hardware.moving ? "软件同步：板端运动中，暂不识别" : hardware.speaker ? "软件同步：等待提示音结束" : `软件同步：等待停稳${remaining === null ? "" : `，剩余 ${remaining} ms`}`;
    $("transport-description").textContent = transport?.owner === "ipad" ? (state.nativeConnected ? "由 iPad 直接连接 QT2595" : "Windows 已释放蓝牙，等待外部设备连接") : "经 Windows 蓝牙控制";
    if (!bridge) $("bridge-note").textContent = transport?.owner === "ipad" ? "Windows 暂不连接 QT2595，可供其他设备连接；点击“改由 Windows 控制”恢复。" : "浏览器通过 Windows 蓝牙连接 QT2595；没有启用网页蓝牙。";
    $("bottom-state").textContent = `${table()?.name || "请选择桌面"} · ${connected ? "硬件在线" : "硬件未就绪"} · 无实时定位`;
    $("connect-ipad").hidden = !bridge || !!state.lease;
    $("use-server").hidden = transport?.owner !== "ipad" && !state.lease;
    $("use-server").textContent = state.lease ? "归还 Windows 控制" : "改由 Windows 控制";
  }

  function sync() {
    const fresh = !!state.observation && performance.now() < state.observationUntil;
    const ready = serviceOnline && (state.map?.transport?.owner === "ipad" ? state.nativeConnected : !!state.status?.actuator?.online);
    const automatic = autoRunning();
    const native = state.map?.transport?.owner === "ipad";
    const feedback = native ? state.nativeState?.telemetry || state.nativeState : state.status?.actuator;
    const cm = rangeCm(feedback);
    const clearAhead = feedback?.ultrasonic_state === "OK" && Number.isFinite(cm) && cm > 15 &&
      Number.isInteger(feedback.sample_age_ms) && feedback.sample_age_ms >= 0 && feedback.sample_age_ms <= 350;
    const locked = speedLocked() || turnRunning() || automatic;
    $("assist-step").disabled = state.busy || locked || !table() || !ready || !fresh || state.observation.centered !== true || !$("path-confirmed").checked;
    $("observe-button").disabled = state.busy || locked || !table() || !state.status?.camera?.online || imagesPaused();
    document.querySelectorAll("[data-direction]").forEach(button => {
      button.disabled = state.busy || automatic || speedLocked() || !table() || !ready || (button.dataset.direction === "forward" && !clearAhead) ||
        (turnRunning() && button.dataset.direction !== state.turnJob?.direction) ||
        (surfaceSurvey?.teaching() && !surfaceSurvey.canDrive(button.dataset.direction));
    });
    ["save-table", "boundary-mode", "undo-point", "close-boundary", "reference-mode", "save-checkpoint"].forEach(id => { $(id).disabled = state.busy || locked || !table(); });
    ["table-select", "new-table", "table-name", "reload-map", "save-geometry", "wheel-diameter", "track-width", "geometry-note", "calibration-repetitions", "calibration-samples", "turn-direction", "connect-ipad", "use-server"].forEach(id => { $(id).disabled = state.busy || locked; });
    $("start-calibration").disabled = state.busy || locked || !table() || !ready || !$("calibration-confirmed").checked;
    $("start-turn").disabled = state.busy || locked || !table() || !ready || !$("turn-confirmed").checked;
    const measuredAngle = Number($("measured-angle").value);
    $("confirm-turn").disabled = state.busy || !turnRunning() || (state.turnJob?.count ?? state.turnJob?.successful_steps ?? 0) < 2 || !(measuredAngle > 0 && measuredAngle <= 360) || !$("turn-note").value.trim();
    $("save-geometry").disabled = state.busy || locked || !table();
    ["target-text", "target-photo", "clear-photo", "path-confirmed"].forEach(id => { $(id).disabled = automatic || state.busy; });
    const targetReady = !!$("target-text").value.trim() || !!$("target-photo").files[0];
    const serverOwnsBLE = state.map?.transport?.owner === "server";
    const reason = !paired ? "请从 Windows 打印的配对链接进入，或在本机打开工作台。" :
      !serviceOnline ? "等待 Windows 工作台连接。" : !serverOwnsBLE ? "请在手动与标定中将蓝牙控制权交给 Windows。" :
      !ready ? "请接通 QT2595 电源，等待机器人连接。" :
      state.status.actuator.firmware !== "OUT13_PERIPHERALS_11" ? "请连接使用 FW11 外设固件的 QT2595。" :
      !state.status.actuator.continuous_forward || !state.status.actuator.step_timing ? "等待板端确认持续前进与计时能力。" :
      state.status.actuator.moving ? "请等待小车停稳。" :
      !state.status.camera?.online ? "请接通车载相机，等待实时画面恢复。" :
      !state.status.model_configured ? "请在 Windows 启动工作台时配置识别服务密钥。" :
      !targetReady ? "请填写目标描述或上传一张参考图。" :
      !$("path-confirmed").checked ? "请确认场地安全后开始。" : "";
    $("start-auto-search").disabled = state.busy || locked || !!reason;
    $("observe-button").disabled ||= !targetReady || !state.status?.model_configured || !serviceOnline;
    $("observe-button").title = !table() ? "请先到桌面地图中选择或新建桌面" : "使用当前摄像头画面识别一次";
    if (table()?.surface?.rectangle || table()?.surface?.corner_trace || table()?.surface?.corner_draft) $("assist-step").disabled = true;
    $("stop-auto-search").disabled = !automatic;
    const note = automatic ? "任务进行中，请保持页面在线，可随时停车。" : reason || (locked || state.busy ? "请等待当前操作结束。" : "已就绪，可以开始寻物。");
    if ($("auto-transport-note").textContent !== note) $("auto-transport-note").textContent = note;
    if (state.observation && !fresh) { $("observation-title").textContent = "观察结果已过期"; $("observation-meta").textContent = "请重新观察后再确认短步。"; }
  }

  async function task(work) { if (state.busy || speedLocked() || autoRunning()) return; state.busy = true; sync(); try { await work(); } catch (error) { message(error.name === "AbortError" ? "请求超时，请检查连接后重试" : error.message, true); } finally { state.busy = false; sync(); } }

  function renderAutoSearch() {
    const job = state.autoJob?.strategy === "earbud_demo" ? null : state.autoJob;
    const labels = {starting: "准备中", observing: "先观察当前朝向", scanning: "转向寻找中", confirming: "确认已找到的目标", orienting: "调整方向", approaching: "确认接近方向", cruising: "仅超声波持续接近", waiting_settle: "等待停稳", waiting_sync: "等待同步新帧", waiting_camera: "等待新图", waiting_model: "等待识别空闲", waiting_interval: "等待识别间隔", stopping: "正在停车", completed: "本轮结束", not_found: "尚未找到", cancelled: "已取消", failed: "任务已停止"};
    const waiting = job?.active === true && ["waiting_settle", "waiting_sync", "waiting_camera", "waiting_model", "waiting_interval"].includes(job.phase);
    $("auto-search-phase").textContent = labels[job?.phase] || "尚未开始";
    $("auto-search-phase").className = `badge ${job?.active && !waiting ? "valid" : job?.phase === "failed" ? "alert" : "neutral"}`;
    const retries = Math.max(0, Number(job?.retry_count) || 0);
    $("auto-search-waiting").hidden = !waiting && retries === 0;
    $("auto-search-waiting").textContent = waiting ? `累计已等待 ${Math.max(0, Math.floor(Number(job.waiting_seconds) || 0))} 秒 · 累计重试 ${retries} 次；保持停车，条件恢复后继续当前任务。` : retries ? `本轮累计重试 ${retries} 次` : "";
    if (job) {
      const scanProgress = job.scan_round > 0 ? `第 ${job.scan_round} 轮 · 本轮 ${job.scan_index ?? 0}/${job.scan_steps ?? "—"} 组 · 累计 ${job.total_scan_groups ?? 0} 组` : job.turn_steps > 0 ? "初始命中后调整方向" : "初始朝向 · 尚未转动";
      const counts = `${scanProgress} · 前进指令 ${job.forward_steps ?? 0} 次 · 转向回执 ${job.turn_steps ?? 0} 步`;
      $("auto-search-status").textContent = [job.detail, job.error, counts].filter(Boolean).join(" · ");
      const observation = job.last_observation;
      $("auto-search-observation").textContent = observation ? `最近识别：${observation.reason || ({visible: "找到目标", absent: "未见目标", uncertain: "目标不确定"})[observation.status] || observation.status || "—"}${observation.centered === true ? " · 位于中区" : ""}` : "";
    } else {
      $("auto-search-status").textContent = "";
      $("auto-search-observation").textContent = "";
    }
    $("auto-search-strategy").textContent = job?.strategy === "observe_then_scan" ? job.chosen_view ? job.chosen_view.scan_index === 0 ? "初始朝向已找到目标：确认并居中后直接前进。" : "转向中已找到目标：停止扫描，确认并居中后前进。" : "策略：先识别当前朝向；未找到才逐组转向观察，找到即确认并接近。" : "";
    $("auto-circle-plan").hidden = true;
    $("auto-circle-plan").textContent = "";
    const cruise = job?.cruise;
    const cruiseLabels = {IDLE: "未启动", RUNNING: "持续前进中", NEAR: "前方近物达到停车门槛", NO_RANGE: "测距无效停车", LEASE_EXPIRED: "控制续租中断停车", TIME_LIMIT: "达到最长时限停车", STOPPED: "已请求停车"};
    $("auto-cruise-state").hidden = !cruise;
    $("auto-cruise-state").textContent = cruise ? `持续接近：${cruiseLabels[String(cruise.state || "").toUpperCase()] || cruise.state || "等待反馈"} · 已运行 ${Math.max(0, Number(cruise.elapsed_s) || 0).toFixed(1)} 秒 / 最长 ${cruise.max_s ?? 20} 秒${Number.isFinite(cruise.distance_cm) ? ` · 超声波 ${cruise.distance_cm.toFixed(1)} cm` : ""}${job?.active && job.phase === "cruising" ? " · 图像接收与识别已暂停" : ""}。超声波不等同于目标距离。` : "";
    if (imagesPaused()) showPausedFrame();
    renderScanViews(job);
    sync();
  }

  function renderScanViews(job) {
    const root = $("auto-scan-views"); root.replaceChildren();
    const views = Array.isArray(job?.scan_views) ? job.scan_views : [];
    const chosen = job?.chosen_view;
    const statusLabel = view => ({visible: "可见", absent: "未见目标", uncertain: "不确定"})[view?.status] || "未确认";
    const centerLabel = view => Array.isArray(view?.center) && view.center.length === 2 && view.center.every(Number.isFinite) ? `图像中心 (${view.center.map(value => value.toFixed(2)).join(", ")})` : "无目标中心";
    for (const view of views) {
      const row = document.createElement("li"), title = document.createElement("strong"), meta = document.createElement("small"), reason = document.createElement("p");
      const selected = chosen && view.turn_step_index === chosen.turn_step_index && view.scan_index === chosen.scan_index;
      const heading = view.scan_index === 0 ? "初始朝向（未转动）" : `第 ${view.scan_round ?? 1} 轮第 ${view.scan_index ?? "—"} 组`;
      title.textContent = `${heading} · ${statusLabel(view)}${selected ? " · 已找到" : ""}`;
      meta.textContent = `画面 ${view.frame_id ?? "—"} · 累计转步 ${view.turn_step_index ?? "—"} · ${centerLabel(view)} · 置信度 ${Number.isFinite(view.confidence) ? view.confidence.toFixed(2) : "—"}`;
      reason.textContent = view.reason || "未提供识别说明。";
      if (selected) row.dataset.selected = "true";
      row.append(title, meta, reason); root.append(row);
    }
    if (!views.length) { const empty = document.createElement("li"); empty.className = "empty-text"; empty.textContent = "尚无本次观察结果。"; root.append(empty); }
    const chosenHeading = chosen?.scan_index === 0 ? "初始朝向" : `第 ${chosen?.scan_round ?? 1} 轮第 ${chosen?.scan_index ?? "—"} 组`;
    $("auto-chosen-view").textContent = chosen ? `已在${chosenHeading}找到 · ${statusLabel(chosen)} · ${centerLabel(chosen)}。前进前用新帧确认目标并居中。` : "尚未找到目标方向。";
    $("auto-return-plan").textContent = "先观察初始朝向；找到即确认并前进，不等待转完一圈。";
  }

  async function pollAutoSearch() {
    if (state.autoPolling) return;
    state.autoPolling = true;
    try {
      const result = await api("/api/auto-search/status" + (ownSearch ? "?session=" + encodeURIComponent(ownSearch) : ""));
      state.autoJob = result.job || null;
      renderAutoSearch();
    } catch (error) {
      if (autoRunning() && ownSearch === state.autoJob.id) {
        $("auto-search-status").textContent = `自动任务连接中断，正在请求停车：${error.message}`;
        await api("/api/auto-search/stop", {}).catch(() => {});
      }
    } finally { state.autoPolling = false; }
  }

  $("start-auto-search").addEventListener("click", () => task(async () => {
    if (!$("path-confirmed").checked) throw new Error("请先确认环扫和接近的场地安全");
    if (state.map?.transport?.owner !== "server") throw new Error("请先改由 Windows 蓝牙控制 QT2595");
    const text = $("target-text").value.trim(), photo = $("target-photo").files[0];
    if (!text && !photo) throw new Error("请填写目标文字或附上一张参考图");
    const body = new FormData();
    body.append("text", text);
    body.append("scan_steps", "6");
    body.append("supervised_scan", "true");
    body.append("operator_confirmed", "true");
    if (photo) body.append("photo", photo);
    invalidateObservation();
    try {
      const result = await api("/api/auto-search/start", body);
      state.autoJob = result.job;
      ownSearch = result.job?.id;
      renderAutoSearch();
      message("自动寻物已开始：先识别当前朝向，未找到才转向；找到后确认并持续接近。可随时停车。");
    } catch (error) {
      await api("/api/auto-search/stop", {}).catch(() => {});
      await pollAutoSearch();
      throw error;
    }
  }));
  $("stop-auto-search").addEventListener("click", stop);

  let calibrationEpoch = 0, turnPolling = false, turnEpoch = 0;
  const numberText = (value, places = 1) => typeof value === "number" && Number.isFinite(value) ? value.toFixed(places) : "—";
  function calibratedData() {
    const data = state.calibrationJob && state.calibrationJob.table_id === table()?.id && state.calibrationJob.result
      ? state.calibrationJob.result : table()?.calibration?.result || table()?.calibration || null;
    return data?.firmware === "OUT13_PERIPHERALS_11" ? data : null;
  }

  function renderCalibration() {
    const item = table(), data = calibratedData();
    $("calibration-table").textContent = item?.name || "请选择桌面";
    const hasDistance = typeof data?.mean_step_mm === "number" && data.mean_step_mm > 0;
    $("mean-step").textContent = hasDistance ? `${numberText(data.mean_step_mm, 2)} mm / 步` : "未标定";
    $("effective-speed").textContent = typeof data?.effective_speed_mm_s === "number" ? `${numberText(data.effective_speed_mm_s, 2)} mm/s` : "未标定";
    const derived = state.geometryTable === item?.id ? state.geometry?.derived : null;
    const omega = derived?.wheel_angular_speed_rad_s ?? data?.wheel_angular_speed_rad_s;
    const rpm = derived?.wheel_rpm ?? data?.wheel_rpm;
    $("wheel-speed").textContent = typeof omega === "number" ? `${numberText(omega, 3)} rad/s · ${numberText(rpm, 2)} RPM` : "未标定";
    $("step-scale").textContent = hasDistance ? `前进约 ${numberText(data.mean_step_mm, 2)} mm / 步 · 示意图无实物比例` : "尚未标定每步距离 · 图上无实物比例";
    $("calibration-source").textContent = hasDistance ? "来源：本桌超声波滚动实测估计与固件 STEP 计时；轮角速度按轮径换算，不是编码器读数。" : "只显示本桌有效实测结果；未标定时不填入假定速度。";
    const job = state.calibrationJob?.table_id === item?.id ? state.calibrationJob : null;
    const labels = {starting: "正在准备", before: "读取前距样本", moving: "执行一次有界短步", settling: "等待停稳", after: "读取后距样本", committing: "保存本桌结果", completed: "标定已完成", cancelled: "已请求取消", failed: "标定失败"};
    $("calibration-status").textContent = job ? `${labels[job.phase] || job.phase} · ${job.progress?.completed || 0}/${job.progress?.total || $("calibration-repetitions").value || 3}${job.error ? ` · ${job.error}` : ""}` : "未开始，本页不会自动进行标定。";
    $("calibration-progress").max = job?.progress?.total || Number($("calibration-repetitions").value) || 3;
    $("calibration-progress").value = job?.progress?.completed || 0;
    const rows = job?.records || data?.records || [];
    const body = $("calibration-records"); body.replaceChildren();
    if (!rows.length) { const tr = document.createElement("tr"), td = document.createElement("td"); td.colSpan = 5; td.textContent = "当前桌面没有实测样本"; tr.append(td); body.append(tr); }
    rows.forEach((row, index) => { const tr = document.createElement("tr"); [row.index ?? index + 1, numberText(row.before?.mean_mm, 2), numberText(row.after?.mean_mm, 2), numberText(row.delta_mm, 2), typeof row.step?.total_us === "number" ? numberText(row.step.total_us / 1000, 2) : "—"].forEach(value => { const td = document.createElement("td"); td.textContent = String(value); tr.append(td); }); body.append(tr); });
    const turn = state.turnJob?.table_id === item?.id ? state.turnJob : null;
    $("turn-status").textContent = turn ? `${turn.direction === "right" ? "右转" : "左转"} · 已成功 ${turn.count ?? turn.successful_steps ?? 0} 步 · ${turn.message || ({completed: "人工测量已保存", cancelled: "记录已取消", invalidated: "记录已失效", ready_for_measurement: "请测量并填写总角度", collecting: "请手动点击同方向短步"})[turn.phase] || turn.phase}` : "尚无正在进行的转角记录";
    renderGeometry(); sync();
  }

  function renderGeometry() {
    const geometry = state.geometryTable === table()?.id ? state.geometry : null;
    const confirmed = geometry?.turn_calibration || {};
    for (const direction of ["left", "right"]) { const record = confirmed[direction]; $(direction === "left" ? "left-turn-result" : "right-turn-result").textContent = record?.valid_for_current_configuration === true && typeof record.mean_deg_per_step === "number" ? `${direction === "left" ? "左转" : "右转"}：约 ${numberText(record.mean_deg_per_step, 2)}° / 步 · 人工实测确认（${record.count} 步，共 ${numberText(record.observed_angle_deg, 1)}°）` : `${direction === "left" ? "左转" : "右转"}：尚无人工实测确认`; }
    const predicted = geometry?.derived?.kinematic_turn_deg_per_step;
    $("geometry-estimate").textContent = typeof predicted?.left === "number" ? `几何预计：左转约 ${numberText(Math.abs(predicted.left), 2)}° / 步，右转约 ${numberText(Math.abs(predicted.right), 2)}° / 步。按两轮等速、无滑移假设，尚非人工测角。` : "几何预计：等待本桌距离标定数据。";
    const desired = Number($("desired-angle").value);
    const fragments = [];
    for (const direction of ["left", "right"]) {
      const actual = confirmed[direction]?.valid_for_current_configuration === true ? confirmed[direction].mean_deg_per_step : null;
      const angle = typeof actual === "number" && actual > 0 ? actual : Math.abs(predicted?.[direction] || 0);
      const supplied = geometry?.suggestions?.target_angle_deg === desired ? geometry.suggestions[direction]?.suggested_steps : null;
      if (desired > 0 && desired <= 360 && angle > 0) fragments.push(`${direction === "left" ? "左转" : "右转"} ${desired}° 建议约 ${typeof supplied === "number" ? supplied : Math.max(1, Math.round(desired / angle))} 步（${actual > 0 ? "人工实测比例" : "几何预计"}）`);
    }
    $("turn-suggestion").textContent = fragments.length ? `${fragments.join("；")}。仅展示，不自动执行。` : "标定后显示建议短步数，不自动执行。";
  }

  async function loadGeometry(writeFields = true) {
    const id = table()?.id; if (!id) { state.geometry = null; state.geometryTable = null; renderGeometry(); return; }
    state.geometryTable = id; state.geometry = null; if (writeFields) { $("wheel-diameter").value = ""; $("track-width").value = ""; $("geometry-note").value = "正在读取本桌尺寸"; } renderGeometry();
    try { const result = await api(`/api/teach/geometry?table_id=${encodeURIComponent(id)}&target_angle_deg=${Number($("desired-angle").value) || 90}`); if (table()?.id !== id) return; state.geometry = result; if (writeFields) { $("wheel-diameter").value = result.geometry?.wheel_diameter_mm ?? 70; $("track-width").value = result.geometry?.track_width_mm ?? 153; $("geometry-note").value = "用户实测输入"; } renderCalibration(); }
    catch (error) { if (table()?.id === id) { state.geometry = null; renderGeometry(); message(`尺寸与转角数据读取失败：${error.message}`, true); } }
  }

  async function cancelCalibration(reason = "用户取消") {
    calibrationEpoch++;
    if (!speedRunning()) return;
    const id = state.calibrationSession;
    state.calibrationJob = {...state.calibrationJob, phase: "cancelled", error: reason}; state.calibrationDrainUntil = performance.now() + 2500; state.calibrationTerminalSession = id; renderCalibration();
    if (state.nativeConnected) nativeCall("command", "0").catch(() => {});
    try { const result = await api("/api/teach/calibration/cancel", {session_id: id}); if (result.pending_command?.external_command === "0") runCalibrationPermit(result.pending_command); state.calibrationJob = result; renderCalibration(); }
    catch (error) { message(`已请求取消，服务端回执未确认：${error.message}`, true); }
  }

  async function runCalibrationPermit(command) {
    if (!command?.permit_id || state.calibrationPermits.has(command.permit_id)) return;
    if (command.external_command !== "0" && !speedRunning()) return;
    state.calibrationPermits.add(command.permit_id); state.calibrationExecuting = true;
    try { await executeResult(command); }
    catch (error) { message(`标定动作未确认：${error.message}`, true); cancelCalibration("蓝牙动作失败，禁止重发"); if (state.nativeConnected) nativeCall("command", "0").catch(() => {}); }
    finally { state.calibrationExecuting = false; if (command.external_command === "0" && terminal(state.calibrationJob)) state.calibrationDrainUntil = 0; sync(); }
  }

  async function pollCalibration() {
    if ((!speedRunning() && performance.now() >= state.calibrationDrainUntil) || state.calibrationPolling) return;
    const id = state.calibrationSession, epoch = calibrationEpoch; state.calibrationPolling = true;
    try {
      const result = await api(`/api/teach/calibration/status?session_id=${encodeURIComponent(id)}`);
      if (epoch !== calibrationEpoch || id !== state.calibrationSession) return;
      const firstTerminal = terminal(result) && state.calibrationTerminalSession !== id;
      state.calibrationJob = result;
      if (firstTerminal) { state.calibrationTerminalSession = id; state.calibrationDrainUntil = performance.now() + 2500; }
      renderCalibration();
      if (result.pending_command) runCalibrationPermit(result.pending_command);
      if (firstTerminal) { $("calibration-confirmed").checked = false; poll(true); loadGeometry(false); }
    }
    catch (error) { if (epoch === calibrationEpoch) { message(`标定状态中断：${error.message}`, true); cancelCalibration("界面心跳或网络中断"); if (state.nativeConnected) nativeCall("command", "0").catch(() => {}); } }
    finally { state.calibrationPolling = false; }
  }

  async function cancelTurn(reason = "用户取消") {
    turnEpoch++;
    if (!turnRunning()) return;
    const id = state.turnSession; state.turnJob = {...state.turnJob, phase: "cancelled", message: reason}; renderCalibration();
    try { await api("/api/teach/turn/cancel", {session_id: id}); }
    catch (error) { message(`转角取消回执未确认：${error.message}`, true); }
  }

  async function pollTurn() {
    if (!turnRunning() || turnPolling) return;
    const id = state.turnSession; turnPolling = true;
    try { const result = await api(`/api/teach/turn/status?session_id=${encodeURIComponent(id)}`); if (id !== state.turnSession || !turnRunning()) return; state.turnJob = {...state.turnJob, ...result}; renderCalibration(); }
    catch (error) { cancelTurn("转角状态连接中断"); message(error.message, true); }
    finally { turnPolling = false; }
  }

  $("save-geometry").addEventListener("click", () => task(async () => { if (!table()) throw new Error("请先选择桌面"); const diameter = Number($("wheel-diameter").value), width = Number($("track-width").value); if (!(diameter > 0) || !(width > 0)) throw new Error("请填写有效的轮径和轮距"); await api("/api/teach/geometry", {table_id: table().id, wheel_diameter_mm: diameter, track_width_mm: width}, "PUT"); await loadGeometry(); message("本桌尺寸已保存，来源为用户实测输入"); }));
  $("start-calibration").addEventListener("click", () => task(async () => { if (speedRunning() || turnRunning()) throw new Error("请先结束当前标定"); if (!table() || !$("calibration-confirmed").checked) throw new Error("请先选择桌面并确认固定目标及路径条件"); if (state.dirty) await saveMap(); const repetitions = Number($("calibration-repetitions").value), samples = Number($("calibration-samples").value); if (!Number.isInteger(repetitions) || repetitions < 2 || repetitions > 8 || !Number.isInteger(samples) || samples < 3 || samples > 7) throw new Error("短步次数为 2–8，每段样本数为 3–7"); invalidateObservation(); const epoch = ++calibrationEpoch; const result = await api("/api/teach/calibration/start", {table_id: table().id, repetitions, samples, operator_confirmed: true}); if (epoch !== calibrationEpoch) { await api("/api/teach/calibration/cancel", {session_id: result.session_id}); return; } state.calibrationSession = result.session_id; state.calibrationJob = result; state.calibrationPermits.clear(); state.calibrationTerminalSession = null; state.calibrationDrainUntil = 0; renderCalibration(); message("速度标定已开始；可随时停车或取消"); pollCalibration(); }));
  $("cancel-calibration").addEventListener("click", () => cancelCalibration());
  $("calibration-confirmed").addEventListener("change", sync);
  $("calibration-repetitions").addEventListener("input", () => { $("start-calibration").textContent = `确认条件，开始 ${$("calibration-repetitions").value || "—"} 次短步标定`; });
  $("start-turn").addEventListener("click", () => task(async () => { if (speedRunning() || turnRunning()) throw new Error("请先结束当前标定"); if (!table() || !$("turn-confirmed").checked) throw new Error("请先确认角度参考和转向空间"); if (state.dirty) await saveMap(); invalidateObservation(); const direction = $("turn-direction").value, id = table().id, epoch = ++turnEpoch; const result = await api("/api/teach/turn/start", {table_id: id, direction, operator_confirmed: true}); if (epoch !== turnEpoch) { await api("/api/teach/turn/cancel", {session_id: result.session_id}); return; } state.turnSession = result.session_id; state.turnJob = {...result, table_id: id, direction}; $("measured-angle").value = ""; $("turn-note").value = ""; renderCalibration(); message("开始人工记录；请自己点击同方向短步，至少两次。停车会取消本轮。"); }));
  $("cancel-turn").addEventListener("click", () => cancelTurn());
  $("confirm-turn").addEventListener("click", () => task(async () => { if (!turnRunning() || (state.turnJob.count ?? 0) < 2) throw new Error("至少完成两次同方向短步后才能确认"); const angle = Number($("measured-angle").value), note = $("turn-note").value.trim(); if (!(angle > 0 && angle <= 360) || !note) throw new Error("请填写 0–360° 内的实际总角度和测量方法"); const result = await api("/api/teach/turn/confirm", {session_id: state.turnSession, measured_angle_deg: angle, measurement_note: note}); state.turnJob = {...state.turnJob, ...result, phase: "completed"}; $("turn-confirmed").checked = false; await loadGeometry(false); renderCalibration(); message("本桌本方向人工测角已保存"); poll(true); }));
  ["turn-confirmed", "measured-angle", "turn-note"].forEach(id => $(id).addEventListener("input", sync));
  $("turn-confirmed").addEventListener("change", sync);
  $("desired-angle").addEventListener("input", renderGeometry);

  async function saveMap() {
    if (!state.map) throw new Error("桌面资料尚未载入");
    const item = table(); if (item) item.name = $("table-name").value.trim() || item.name;
    if (item?.boundary?.length && (item.boundary.length < 3 || !state.closed)) throw new Error("请先用至少三个参考点闭合边界，再保存");
    const saved = await api("/api/teach/map", {revision: state.map.revision, active_table_id: state.map.active_table_id, tables: state.map.tables}, "PUT");
    state.map = saved; state.dirty = false; renderMap(); message("桌面名称与人工边界参考已保存");
  }

  $("new-table").addEventListener("click", () => task(async () => { if (!state.map) state.map = await api("/api/teach/map"); if (state.dirty) await saveMap(); const id = `table_${Date.now().toString(36)}`; state.map.tables.push({id, name: `桌面 ${state.map.tables.length + 1}`, boundary: [], notes: "", checkpoints: []}); state.map.active_table_id = id; state.point = null; state.closed = true; state.dirty = true; renderMap(); await saveMap(); await api("/api/teach/select", {table_id: id}); invalidateObservation(); }));
  $("table-select").addEventListener("change", event => task(async () => { const id = event.target.value; if (state.dirty) await saveMap(); await api("/api/teach/select", {table_id: id}); state.map.active_table_id = id; state.point = null; state.closed = true; state.boundaryMode = false; invalidateObservation(); renderMap(); poll(true); }));
  $("table-name").addEventListener("input", () => { state.dirty = true; });
  $("save-table").addEventListener("click", () => task(saveMap));
  $("reload-map").addEventListener("click", () => task(async () => { state.dirty = false; state.map = await api("/api/teach/map"); state.point = null; state.closed = true; invalidateObservation(); renderMap(); message("已重新读取保存的桌面资料"); }));
  $("boundary-mode").addEventListener("click", () => { state.boundaryMode = true; drawMap(); });
  $("reference-mode").addEventListener("click", () => { state.boundaryMode = false; drawMap(); });
  $("undo-point").addEventListener("click", () => { if (!table()) return; (table().boundary ||= []).pop(); state.closed = false; state.dirty = true; drawMap(); });
  $("close-boundary").addEventListener("click", () => { if ((table()?.boundary?.length || 0) < 3) return message("至少标出三个边界参考点后才能闭合", true); state.closed = true; state.boundaryMode = false; state.dirty = true; drawMap(); message("边界参考已闭合，请点击保存"); });
  function mapPoint(x, y) { if (!table() || state.busy || speedLocked() || turnRunning() || autoRunning()) return; const point = [Math.max(.01, Math.min(.99, x)), Math.max(.01, Math.min(.99, y))]; if (state.boundaryMode) { const boundary = table().boundary ||= []; if (boundary.length >= 64) return message("边界最多 64 个参考点", true); boundary.push(point); state.closed = false; state.dirty = true; } else state.point = point; drawMap(); }
  $("table-map").addEventListener("click", event => { const rect = event.currentTarget.getBoundingClientRect(); mapPoint((event.clientX - rect.left) / rect.width, (event.clientY - rect.top) / rect.height); });
  $("table-map").addEventListener("keydown", event => { if (speedRunning() || turnRunning()) return; if (event.key === "Enter" || event.key === " ") { event.preventDefault(); mapPoint(...(state.point || [.5, .5])); } else if (["ArrowUp", "ArrowDown", "ArrowLeft", "ArrowRight"].includes(event.key)) { event.preventDefault(); const point = state.point || [.5, .5]; state.point = [Math.max(.01, Math.min(.99, point[0] + (event.key === "ArrowRight" ? .025 : event.key === "ArrowLeft" ? -.025 : 0))), Math.max(.01, Math.min(.99, point[1] + (event.key === "ArrowDown" ? .025 : event.key === "ArrowUp" ? -.025 : 0)))]; drawMap(); } });
  $("save-checkpoint").addEventListener("click", () => task(async () => { if (!table()) throw new Error("请先选择桌面"); const label = $("checkpoint-label").value.trim(); if (!label) throw new Error("请给照片标记填写名称"); if (!state.frameId) throw new Error("当前没有可保存的新鲜画面"); await api("/api/teach/checkpoint", {table_id: table().id, label, kind: $("checkpoint-kind").value, expected_frame_id: state.frameId}); addLog(`保存照片参考：${label}；不代表实车定位`); message("当前照片标记已保存"); poll(true); }));
  document.querySelectorAll("[data-direction]").forEach(button => button.addEventListener("click", () => task(async () => {
    const direction = button.dataset.direction;
    if (surfaceSurvey?.teaching()) {
      if (surfaceSurvey.canDrive(direction)) await surfaceSurvey.drive(direction);
      return;
    }
    invalidateObservation();
    await executeResult(await api("/api/teach/motion", {direction, table_id: table().id}));
    addLog(`人工短步${({forward:"前进", backward:"后退", left:"左转", right:"右转"})[direction]} · 已收到硬件回执`);
    message("单次短步已处理，请观察实车后继续");
    pollTurn(); poll(true);
  })));
  ["stop-top", "stop-pad", "stop-bottom"].forEach(id => $(id).addEventListener("click", stop));
  $("path-confirmed").addEventListener("change", sync);

  $("target-photo").addEventListener("change", event => {
    if (state.photoUrl) URL.revokeObjectURL(state.photoUrl);
    const input = event.currentTarget;
    let file = input.files[0];
    if (file && (file.size > 8 * 1024 * 1024 || !["image/jpeg", "image/png", "image/webp"].includes(file.type))) {
      message("请选择 8 MiB 以内的 JPEG、PNG 或 WebP 图片。", true);
      file = null; input.value = "";
    } else if (file) message("参考图已添加。");
    state.photoUrl = file ? URL.createObjectURL(file) : null;
    $("target-preview").hidden = $("clear-photo").hidden = !file;
    if (file) $("target-preview").src = state.photoUrl;
    else $("target-preview").removeAttribute("src");
    invalidateObservation();
  });
  $("clear-photo").addEventListener("click", () => { $("target-photo").value = ""; $("target-photo").dispatchEvent(new Event("change")); });
  $("target-text").addEventListener("input", invalidateObservation);
  $("observe-form").addEventListener("submit", event => { event.preventDefault(); task(async () => { invalidateObservation(); const epoch = observationEpoch; const text = $("target-text").value.trim(); const photo = $("target-photo").files[0]; if (!text && !photo) throw new Error("请填写目标文字或附上一张参考图"); const body = new FormData(); body.append("text", text); body.append("table_id", table().id); if (photo) body.append("photo", photo); $("observation-title").textContent = "正在识别本次采样图片…"; if (state.nativeConnected) nativeCall("command", "W").catch(() => {}); try { const result = await api("/api/assist/observe", body); if (epoch !== observationEpoch) throw new Error("观察期间操作已改变，结果已丢弃，请重新观察"); state.observation = result; state.observationUntil = performance.now() + Math.max(0, Number(result.expires_in_s) || 0) * 1000; $("observation-title").textContent = result.centered === true ? "当前画面：目标位于中区" : result.status === "visible" ? "发现目标，请调整方向后再观察" : "当前画面尚未可靠确认目标"; $("observation-reason").textContent = result.reason || "请以本次画面和实车状态为准"; $("observation-meta").textContent = `画面 ${result.frame_id ?? "—"} · 只适用于本次观察 · 不推算行驶距离`; if (state.nativeConnected) nativeCall("command", result.centered === true ? "F" : "Y").catch(() => {}); message("观察已完成，车轮没有自动启动"); } catch (error) { $("observation-title").textContent = "本次观察未完成"; $("observation-reason").textContent = error.message; if (state.nativeConnected) nativeCall("command", "Y").catch(() => {}); throw error; } }); });
  $("assist-step").addEventListener("click", () => task(async () => { if (!state.observation || performance.now() >= state.observationUntil || !$("path-confirmed").checked) throw new Error("请重新观察，并确认前方畅通"); const observation = state.observation; invalidateObservation(); await executeResult(await api("/api/assist/step", {observation_id: observation.observation_id, table_id: table().id, operator_confirmed: true})); addLog("目标中区确认后，执行一次短步前进；无位置推算"); message("本次短步已处理。继续接近需要重新观察、重新确认"); poll(true); }));

  $("connect-ipad").addEventListener("click", () => task(async () => { invalidateObservation(); const lease = await api("/api/teach/transport", {owner: "ipad"}); state.lease = lease.lease_id; try { const result = await nativeCall("connect"); state.nativeConnected = result.connected !== false; if (result.state) { state.nativeState = result.state; await publishTelemetry(result.state); } else { const latest = await nativeCall("state"); if (latest.state) await publishTelemetry(latest.state); } message("iPad 已连接 QT2595，控制前请检查硬件状态"); } catch (error) { await returnToServer(true); throw error; } poll(true); }));
  $("use-server").addEventListener("click", () => returnToServer());
  if (bridge) { $("connect-ipad").hidden = false; $("bridge-note").textContent = "iPad App 可直接连接 QT2595；接管时会先释放 Windows 蓝牙。"; }

  function blankFrame(detail) {
    $("live-frame").hidden = true;
    $("live-frame").removeAttribute("src");
    $("frame-empty").hidden = false;
    $("frame-empty-message").textContent = detail;
    $("camera-help").textContent = imagesPaused() ? "停车后恢复取景。" : !serviceOnline ? "连接到 Windows 工作台后会自动重试。" : "请检查相机供电和局域网连接，收到新帧后自动恢复。";
    $("camera-retry").hidden = imagesPaused();
    $("frame-stage").classList.remove("has-frame");
    $("camera-state").textContent = detail;
    $("frame-metadata").textContent = "暂无实时画面";
    state.frameId = null; state.lastFrameAt = 0;
    if (state.frameUrl) { URL.revokeObjectURL(state.frameUrl); state.frameUrl = null; }
  }
  function showPausedFrame() {
    blankFrame("持续接近期间暂停图像接收");
    $("frame-metadata").textContent = "图像接收与识别已暂停；超声波和蓝牙反馈继续更新";
    $("capture-policy").textContent = "当前持续前进只依据超声波停车，不读取新图。摄像头仍独立供电，暂停的是主机接收与识别。";
  }
  async function pollFrame() {
    if (frameBusy || document.hidden) return; frameBusy = true;
    try {
      if (imagesPaused()) { showPausedFrame(); return; }
      if (!state.status?.camera?.online) { blankFrame("摄像头离线"); return; }
      if (state.frameUrl && state.frameId === state.status.frame_id) return;
      const frameId = state.status.frame_id;
      const response = await fetch(`/api/frame.jpg?t=${Date.now()}`, {cache: "no-store", signal: AbortSignal.timeout(4000)}); if (!response.ok) throw new Error("没有可用新帧");
      const blob = await response.blob(); const url = URL.createObjectURL(blob); const image = new Image(); image.src = url; try { await image.decode(); } catch (error) { URL.revokeObjectURL(url); throw error; }
      if (imagesPaused()) { URL.revokeObjectURL(url); showPausedFrame(); return; }
      if (!serviceOnline || !state.status?.camera?.online || frameId !== state.status.frame_id) { URL.revokeObjectURL(url); return; }
      if (state.frameUrl) URL.revokeObjectURL(state.frameUrl); state.frameUrl = url; $("live-frame").src = url; $("live-frame").hidden = false; $("frame-empty").hidden = true; $("frame-stage").classList.add("has-frame"); state.lastFrameAt = performance.now(); state.frameId = frameId;
      const interval = Number(state.status.vision_strategy?.sampling_s) || 2;
      const ignoreChanges = state.status.vision_strategy?.ignore_scene_changes === true;
      $("capture-policy").textContent = ignoreChanges ? `约每 ${interval} 秒取一帧；不检查画面变化、抖动或曝光。结果仍有有效期。` : "画面稳定后识别；明显变化或断流时重新观察。";
      $("camera-state").textContent = ignoreChanges ? "定时采样，可识别" : state.status.stable ? "画面就绪，可识别" : "等待场景稳定";
      $("frame-metadata").textContent = `画面 ${state.frameId ?? "—"} · 约每 ${interval} 秒读取一次`;
      $("capture-policy").textContent = ignoreChanges ? `每 ${interval} 秒取新帧，不检查画面变化、抖动或曝光。` : "画面变化后等待稳定；断流时重新观察。";
      $("orientation-state").textContent = (state.status.vision_strategy?.mirrored ? "当前配置：镜像" : "当前配置：正向") + (state.status.vision_strategy?.rotation_degrees ? ` · 已旋转 ${state.status.vision_strategy.rotation_degrees}°` : "");
    } catch (_) { if (imagesPaused()) showPausedFrame(); else { blankFrame("读取失败，画面已清空"); invalidateObservation(); } }
    finally { frameBusy = false; }
  }

  async function poll(force = false) {
    if (polling) return; polling = true;
    try {
      state.status = await api("/api/status");
      if (force || Date.now() - lastMapPoll > 2500) { const next = await api("/api/teach/map"); lastMapPoll = Date.now(); if (state.lease && (next.transport?.owner !== "ipad" || next.transport?.lease_id !== state.lease) && !state.handover) { state.handover = true; state.lease = null; state.nativeConnected = false; invalidateObservation(); nativeCall("command", "0").catch(() => {}).then(() => nativeCall("disconnect").catch(() => {})).finally(() => { state.handover = false; syncHardware(); }); message("控制权已改变，已请求 iPad 蓝牙停车并断开"); } if (!state.dirty) { const old = state.map?.active_table_id; state.map = next; if (old && old !== next.active_table_id) { cancelCalibration("当前桌面已改变"); cancelTurn("当前桌面已改变"); invalidateObservation(); state.point = null; } renderMap(); } else { state.map.transport = next.transport; state.map.motion_log = next.motion_log; syncHardware(); renderLog(); } }
      if (!serviceOnline) message("");
      serviceOnline = true;
      $("connection-state").textContent = "工作台在线"; $("connection-state").className = "badge valid";
      if (imagesPaused()) showPausedFrame();
      else if (!state.status.camera?.online) { blankFrame("摄像头离线"); if (state.observation) invalidateObservation(); }
      if (state.observation && state.status.scene_version !== undefined && state.observation.scene_version !== undefined && state.status.scene_version !== state.observation.scene_version) invalidateObservation();
      syncHardware(); sync(); pollFrame();
    } catch (error) { serviceOnline = false; state.status = null; $("connection-state").textContent = "工作台连接中断"; $("connection-state").className = "badge alert"; blankFrame("工作台离线"); invalidateObservation(); syncHardware(); cancelCalibration("网络连接中断"); cancelTurn("网络连接中断"); message(error.message, true); if ((state.nativeConnected || state.lease) && !state.handover) returnToServer(true); }
    finally { polling = false; }
  }

  async function connectSession() {
    if (checkingSession) return;
    checkingSession = true;
    try {
      const token = new URLSearchParams(location.hash.slice(1)).get("pair");
      if (token) { await api("/api/ipad/pair", {token}); history.replaceState(null, "", location.pathname + location.search); }
      paired = (await api("/api/ipad/session")).paired === true;
      if (!paired) throw Error("请使用 Windows 工作台本次打印的 iPad 配对链接打开。");
      if (!surfaceSurvey) surfaceSurvey = window.initSurfaceSurvey(api);
      await poll(true);
      await pollAutoSearch();
    } catch (error) { $("connection-state").textContent = "尚未连接"; blankFrame("等待工作台连接"); syncHardware(); message(error.message, true); }
    finally { checkingSession = false; sync(); }
  }
  $("camera-retry").onclick = async () => {
    const button = $("camera-retry");
    button.disabled = true; button.textContent = "正在检查…";
    try { if (paired) await poll(true); else await connectSession(); } finally { button.disabled = false; button.textContent = "重新检查"; }
  };
  function initialize() {
    connectSession();
    setInterval(() => { if (paired) { poll(); pollAutoSearch(); } }, 1000); setInterval(() => { if (paired) { pollCalibration(); pollTurn(); } }, 750); setInterval(() => { sync(); const maxAge = Math.max(5000, (Number(state.status?.vision_strategy?.frame_max_age_s) || 5) * 1000); if (!imagesPaused() && state.lastFrameAt && performance.now() - state.lastFrameAt > maxAge) { blankFrame("最近画面已过期"); invalidateObservation(); } }, 500);
  }
  window.addEventListener("pagehide", () => {
    if (!(state.busy || state.nativeConnected || speedRunning() || turnRunning() || surfaceSurvey?.ownsActive() || (autoRunning() && ownSearch === state.autoJob.id))) return;
    if (speedRunning()) fetch("/api/teach/calibration/cancel", {method:"POST",headers:{"Content-Type":"application/json","X-ReFind-iPad":"1"},body:JSON.stringify({session_id:state.calibrationSession}),keepalive:true}).catch(() => {}); if (turnRunning()) fetch("/api/teach/turn/cancel", {method:"POST",headers:{"Content-Type":"application/json","X-ReFind-iPad":"1"},body:JSON.stringify({session_id:state.turnSession}),keepalive:true}).catch(() => {}); if (state.nativeConnected && bridge) bridge.postMessage({id: `stop-${Date.now()}`, action: "command", command: "0"}); fetch("/api/teach/stop", {method: "POST", headers: {"Content-Type": "application/json", "X-ReFind-iPad": "1"}, body: "{}", keepalive: true}).catch(() => {}); });
  document.addEventListener("visibilitychange", () => { if (document.hidden) { cancelCalibration("页面进入后台"); cancelTurn("页面进入后台"); if (autoRunning() && ownSearch === state.autoJob.id) stop(); } });
  initialize();
})();
