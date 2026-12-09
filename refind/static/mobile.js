"use strict";

const byId = (id) => document.getElementById(id);
const stateNames = {
  idle: "待命", surveying: "正在巡查", searching: "正在寻物", returning: "正在归位",
  complete: "已完成", stopped: "已停车", error: "行动异常",
};
const targetNames = {
  pending: ["待查找", "neutral"], searching: ["查找中", "neutral"],
  checking: ["确认中", "neutral"], planned: ["待复核", "past"],
  found: ["已确认", "valid"], visible: ["已确认", "valid"],
  missing: ["未确认", "alert"], not_found: ["未确认", "alert"],
  unconfirmed: ["未确认", "alert"], uncertain: ["不确定", "past"], last_seen: ["上次见到", "past"],
  unreachable: ["无法到达", "alert"], skipped: ["已跳过", "neutral"],
};
const activeStates = new Set(["surveying", "searching", "returning"]);
const mapLayers = {
  edges: byId("mobile-map-edges"), route: byId("mobile-map-route"),
  points: byId("mobile-map-points"), robot: byId("mobile-map-robot"),
  scale: byId("mobile-map-scale"),
};
const navButtons = [byId("mobile-survey"), byId("mobile-return"), byId("mobile-find")];
const stopButton = byId("mobile-stop");
const roadSelect = byId("mobile-road-select");
const roadToggle = byId("mobile-road-toggle");
const query = byId("mobile-query");
const frame = byId("mobile-frame");
const cameraStatus = byId("mobile-camera-state");
const timestampFormat = new Intl.DateTimeFormat("zh-CN", { dateStyle: "short", timeStyle: "short" });
let currentStatus;
let connected = false;
let command;
let stopping = false;
let updatingRoad = false;
let requestVersion = 0;
let geometryKey = "";
let mapGeometry;
let overlayKey = "";
let targetKey = "";
let frameUrl = "";
let frameRequestedAt = 0;
let roadKey = "";
let roads = [];

function setText(node, text) {
  if (node.textContent !== text) node.textContent = text;
}

function labelBadge(node, label, style = "neutral") {
  setText(node, label);
  node.className = `badge ${style}`;
}

function updateControls() {
  const canMove = connected && currentStatus?.enabled === true && !command && !stopping && !updatingRoad;
  const active = activeStates.has(currentStatus?.state);
  navButtons.forEach((button) => { button.disabled = !canMove || active; });
  stopButton.disabled = !(currentStatus?.enabled || command) || stopping;
  roadToggle.disabled = !canMove || !roads[roadSelect.value];
}

function commandError(message = "") {
  const node = byId("mobile-command-error");
  setText(node, message);
  node.hidden = !message;
}

function statusMessage(state, message) {
  byId("mobile-status").dataset.state = state;
  setText(byId("mobile-state"), stateNames[state] || (state === "offline" ? "暂时离线" : "等待状态"));
  setText(byId("mobile-message"), message || "");
}

function applyStatus(status) {
  currentStatus = status;
  connected = true;
  const demo = ["demo", "sim", "simulated", "simulation"].includes(status.mode);
  const mode = !status.enabled ? "未启用" : demo ? "模拟运行" : "实车模式";
  labelBadge(byId("mobile-mode"), mode, status.enabled ? (demo ? "past" : "valid") : "neutral");
  statusMessage(status.state, status.message);
  const localized = status.localized === true;
  labelBadge(byId("mobile-localization"), localized ? "定位有效" : "等待定位", localized ? "valid" : "neutral");
  const pose = asPoint(status.pose);
  setText(byId("mobile-position"), pose ? `${pose.x.toFixed(2)}, ${pose.y.toFixed(2)} m` : "—");
  setText(byId("mobile-heading-value"), Number.isFinite(pose?.heading) ? `${headingDegrees(pose.heading)}°` : "—");
  const checked = [...(status.coverage || []), ...(status.visited || [])];
  drawMap(status.map, status.route, checked, status.targets, status.current_waypoint, pose, localized);
  showTargets(status.targets, status.map?.waypoints);
  showRoads(status.map);
  refreshFrame(status.frame_url);
  updateControls();
}

function asPoint(value) {
  const point = Array.isArray(value) ? { x: value[0], y: value[1], heading: value[2] } : value;
  return Number.isFinite(point?.x) && Number.isFinite(point?.y) ? point : null;
}

function headingDegrees(radians) {
  return ((Math.round(radians * 180 / Math.PI) % 360) + 360) % 360;
}

function svg(tag, attributes, text) {
  const node = document.createElementNS("http://www.w3.org/2000/svg", tag);
  Object.entries(attributes).forEach(([name, value]) => node.setAttribute(name, value));
  if (text !== undefined) node.textContent = text;
  return node;
}

function mapLine(points, style) {
  return svg("polyline", { points: points.map(({ x, y }) => `${x.toFixed(1)},${y.toFixed(1)}`).join(" "), class: style });
}

function fitMap(waypoints, edges) {
  const points = [...waypoints, ...edges.flatMap((edge) => edge.points)];
  const minX = Math.min(...points.map((point) => point.x));
  const maxX = Math.max(...points.map((point) => point.x));
  const minY = Math.min(...points.map((point) => point.y));
  const maxY = Math.max(...points.map((point) => point.y));
  const scale = Math.min(630 / Math.max(.4, maxX - minX), 315 / Math.max(.4, maxY - minY));
  const midX = (minX + maxX) / 2;
  const midY = (minY + maxY) / 2;
  return { scale, project: ({ x, y }) => ({ x: 400 + (x - midX) * scale, y: 222 - (y - midY) * scale }) };
}

function directionMarker(points) {
  const segments = points.slice(1).map((b, index) => {
    const a = points[index];
    return { a, b, length: Math.hypot(b.x - a.x, b.y - a.y) };
  });
  const length = segments.reduce((sum, segment) => sum + segment.length, 0);
  let remaining = length * .54;
  for (const segment of segments) {
    const { a, b, length: size } = segment;
    if (size === 0) continue;
    if (remaining > size) {
      remaining -= size;
      continue;
    }
    if (length < 26) return null;
    const dx = (b.x - a.x) / size;
    const dy = (b.y - a.y) / size;
    const x = a.x + dx * remaining - dy * 3.5;
    const y = a.y + dy * remaining + dx * 3.5;
    return svg("line", { x1: x - dx * 10, y1: y - dy * 10, x2: x, y2: y, "marker-end": "url(#mobile-edge-arrow)", class: "direction-line" });
  }
  return null;
}

function updateMapGeometry(map) {
  const nextKey = JSON.stringify(map || null);
  if (geometryKey === nextKey) return;
  geometryKey = nextKey;
  overlayKey = "";
  mapGeometry = null;
  Object.values(mapLayers).forEach((layer) => layer.replaceChildren());
  const waypoints = (map?.waypoints || []).filter(asPoint);
  byId("mobile-no-map").hidden = waypoints.length > 0;
  byId("mobile-blocked-legend").hidden = !(map?.edges || []).some((edge) => edge.blocked);
  if (!waypoints.length) {
    setText(byId("mobile-map-description"), "场地地图不可用。");
    return;
  }
  const waypointById = new Map(waypoints.map((point) => [point.id, point]));
  const edges = (map.edges || []).flatMap((edge) => {
    const start = waypointById.get(edge.start);
    const goal = waypointById.get(edge.goal);
    if (!start || !goal) return [];
    return [{ ...edge, points: [start, ...(edge.points || []).map(asPoint).filter(Boolean), goal] }];
  });
  const { project, scale } = fitMap(waypoints, edges);
  mapGeometry = { waypoints, waypointById, project, home: map.home };
  for (const edge of edges) {
    const points = edge.points.map(project);
    mapLayers.edges.append(mapLine(points, edge.blocked ? "edge-line edge-blocked" : "edge-line"));
    const arrow = edge.blocked ? null : directionMarker(points);
    if (arrow) mapLayers.edges.append(arrow);
  }
  const units = [0.1, 0.2, 0.5, 1, 2, 5, 10, 20, 50, 100];
  const metres = units.find((value) => value * scale >= 52);
  if (metres) {
    const start = 25;
    const end = start + metres * scale;
    const y = 420;
    mapLayers.scale.append(
      svg("path", { d: `M ${start} ${y - 4} V ${y + 3} H ${end} V ${y - 4}`, class: "map-scale-line" }),
      svg("text", { x: start, y: y - 9, class: "map-scale-label" }, `${metres} m`),
    );
  }
}

function drawMap(map, route, visited, targets, current, pose, localized) {
  updateMapGeometry(map);
  if (!mapGeometry) return;
  const { waypoints, waypointById, project, home } = mapGeometry;
  const goalIds = (targets || []).map((target) => target.waypoint).filter(Boolean);
  const nextOverlayKey = JSON.stringify([route, visited, goalIds, current]);
  if (overlayKey !== nextOverlayKey) {
    overlayKey = nextOverlayKey;
    const shownRoute = (Array.isArray(route) ? route : route?.path || []).map(asPoint).filter(Boolean);
    mapLayers.route.replaceChildren();
    if (shownRoute.length > 1) mapLayers.route.append(mapLine(shownRoute.map(project), "planned-line"));
    const checked = new Set(visited || []);
    const goals = new Set(goalIds);
    mapLayers.points.replaceChildren(...waypoints.map((point) => {
      const { x, y } = project(point);
      const isHome = point.id === home;
      const group = svg("g", {});
      const style = ["waypoint", checked.has(point.id) ? "waypoint-visited" : "", goals.has(point.id) ? "waypoint-goal" : "", isHome ? "waypoint-home" : ""].filter(Boolean).join(" ");
      if (point.id === current) group.append(svg("circle", { cx: x, cy: y, r: 14, class: "waypoint-here" }));
      group.append(isHome ? svg("rect", { x: x - 7, y: y - 7, width: 14, height: 14, rx: 2, class: style }) :
        svg("circle", { cx: x, cy: y, r: 6, class: style }));
      const align = x > 645 ? "end" : "start";
      group.append(svg("text", { x: x + (align === "start" ? 12 : -12), y: y - 12, "text-anchor": align, class: "waypoint-label" }, point.label || point.id));
      return group;
    }));
  }
  mapLayers.robot.replaceChildren();
  if (pose) {
    const { x, y } = project(pose);
    const rotation = Number.isFinite(pose.heading) ? -headingDegrees(pose.heading) : 0;
    const vehicle = svg("g", { transform: `translate(${x},${y}) rotate(${rotation})`, class: localized ? "" : "robot-estimate" });
    vehicle.append(svg("circle", { cx: 0, cy: 0, r: 12, class: "robot-halo" }));
    vehicle.append(svg("path", { d: "M 8 0 L -5 -5 L -3 0 L -5 5 Z", class: "robot-arrow" }));
    mapLayers.robot.append(vehicle);
  }
  const currentLabel = waypointById.get(current)?.label || current;
  const description = [`场地包含 ${waypoints.length} 个观察点，已观察 ${new Set(visited).size} 个。`, currentLabel ? `当前观察点为${currentLabel}。` : "", pose ? `车辆位于 ${pose.x.toFixed(2)}, ${pose.y.toFixed(2)} 米。` : "车辆位置尚未确认。"].join("");
  setText(byId("mobile-map-description"), description);
}

function showRoads(map) {
  const edges = map?.edges || [];
  const nextKey = JSON.stringify(edges.map(({ start, goal, blocked }) => [start, goal, blocked]));
  if (roadKey === nextKey) return;
  roadKey = nextKey;
  const previous = roads[roadSelect.value];
  roads = edges;
  byId("mobile-road-details").hidden = !roads.length;
  const labels = new Map((map?.waypoints || []).map(({ id, label }) => [id, label || id]));
  roadSelect.replaceChildren(...roads.map(({ start, goal, blocked }, index) => {
    const option = document.createElement("option");
    option.value = String(index);
    option.textContent = `${labels.get(start) || start} → ${labels.get(goal) || goal}${blocked ? "（阻塞）" : ""}`;
    if (previous?.start === start && previous?.goal === goal) option.selected = true;
    return option;
  }));
  updateRoadLabel();
}

function updateRoadLabel() {
  setText(roadToggle, roads[roadSelect.value]?.blocked ? "恢复通行" : "标记阻塞");
  updateControls();
}

async function toggleRoad() {
  const route = roads[roadSelect.value];
  if (roadToggle.disabled || !route) return;
  const version = ++requestVersion;
  const errorMessage = byId("mobile-road-error");
  errorMessage.hidden = true;
  updatingRoad = true;
  updateControls();
  try {
    const { start, goal, blocked } = route;
    const status = await mobileRequest("block", { start, goal, blocked: !blocked }, "POST");
    if (version === requestVersion) applyStatus(status);
  } catch (error) {
    if (version === requestVersion) {
      setText(errorMessage, error.message);
      errorMessage.hidden = false;
    }
  } finally {
    updatingRoad = false;
    updateControls();
  }
}

function localUrl(raw) {
  if (typeof raw !== "string" || !raw) return null;
  try {
    const url = new URL(raw, window.location.href);
    return url.origin === window.location.origin && /^https?:$/.test(url.protocol) ? url : null;
  } catch {
    return null;
  }
}

function showTargets(rawTargets, waypoints) {
  const targets = rawTargets || [];
  const labels = new Map((waypoints || []).map(({ id, label }) => [id, label]));
  const nextKey = JSON.stringify([targets, [...labels]]);
  if (targetKey === nextKey) return;
  targetKey = nextKey;
  const list = byId("mobile-targets");
  const count = byId("mobile-target-count");
  list.hidden = !targets.length;
  count.hidden = !targets.length;
  byId("mobile-no-targets").hidden = targets.length > 0;
  setText(count, `${targets.length} 件`);
  list.replaceChildren(...targets.map((target) => {
    const title = target.label || target.id;
    const row = document.createElement("li");
    row.className = "mobile-target";
    const summary = document.createElement("div");
    const name = document.createElement("strong");
    setText(name, title);
    summary.append(name);
    const details = document.createElement("p");
    const location = labels.get(target.waypoint) || target.waypoint;
    const seenAt = target.seen_at ? new Date(target.seen_at) : null;
    const observedAt = seenAt && Number.isFinite(seenAt.getTime()) ? timestampFormat.format(seenAt) : "";
    const description = [location, observedAt, target.reason].filter(Boolean).join(" · ");
    if (description) {
      setText(details, description);
      summary.append(details);
    }
    const badge = document.createElement("span");
    labelBadge(badge, ...(targetNames[target.status] || ["待查找", "neutral"]));
    row.append(summary, badge);
    const evidence = localUrl(target.image_url);
    if (evidence) {
      const link = document.createElement("a");
      link.className = "mobile-evidence";
      link.href = evidence.href;
      link.target = "_blank";
      link.rel = "noopener";
      link.setAttribute("aria-label", `查看${title}的观察证据`);
      const thumbnail = document.createElement("img");
      thumbnail.alt = "";
      thumbnail.src = evidence.href;
      thumbnail.loading = "lazy";
      link.append(thumbnail, document.createTextNode("查看证据"));
      summary.append(link);
    }
    return row;
  }));
}

function refreshFrame(rawUrl) {
  const url = localUrl(rawUrl);
  if (!url) {
    frameUrl = "";
    frameRequestedAt = 0;
    frame.hidden = true;
    frame.removeAttribute("src");
    byId("mobile-no-frame").hidden = false;
    setText(byId("mobile-no-frame"), "等待车载摄像头画面");
    labelBadge(cameraStatus, "等待画面");
    return;
  }
  const now = Date.now();
  if (frameUrl === url.href && now - frameRequestedAt < 1200) return;
  frameUrl = url.href;
  frameRequestedAt = now;
  url.searchParams.set("preview", now);
  frame.src = url.href;
}

frame.addEventListener("load", () => {
  if (!frameUrl) return;
  frame.hidden = false;
  byId("mobile-no-frame").hidden = true;
  labelBadge(cameraStatus, "最近观察", "valid");
});
frame.addEventListener("error", () => {
  frame.hidden = true;
  byId("mobile-no-frame").hidden = false;
  setText(byId("mobile-no-frame"), "暂未取得车载画面");
  labelBadge(cameraStatus, "等待画面");
});

async function mobileRequest(endpoint, body, method = "GET") {
  const controller = new AbortController();
  const timeout = window.setTimeout(() => controller.abort(), method === "GET" ? 3500 : 6500);
  try {
    const response = await fetch(`/api/mobile/${endpoint}`, {
      method, signal: controller.signal, cache: "no-store",
      headers: body === undefined ? undefined : { "Content-Type": "application/json" },
      body: body === undefined ? undefined : JSON.stringify(body),
    });
    let payload;
    try { payload = await response.json(); } catch { payload = null; }
    if (!response.ok || !payload) {
      const message = typeof payload?.detail === "string" ? payload.detail : `请求失败（${response.status}）`;
      throw new Error(message);
    }
    return payload;
  } catch (error) {
    if (controller.signal.aborted) throw new Error("请求超时，请检查 ReFind 服务连接。");
    throw error;
  } finally {
    window.clearTimeout(timeout);
  }
}

async function pollStatus() {
  const version = requestVersion;
  try {
    if (command || stopping || updatingRoad) return;
    const status = await mobileRequest("status");
    if (version === requestVersion) applyStatus(status);
  } catch {
    if (version === requestVersion) {
      connected = false;
      statusMessage("offline", "暂时无法读取小车状态，正在重新连接。");
      labelBadge(byId("mobile-mode"), "连接中断", "alert");
      labelBadge(byId("mobile-localization"), "状态待刷新");
      updateControls();
    }
  } finally {
    window.setTimeout(pollStatus, activeStates.has(currentStatus?.state) ? 300 : 900);
  }
}

async function runCommand(action, body) {
  if (command || stopping || updatingRoad || !connected || !currentStatus?.enabled || activeStates.has(currentStatus.state)) return;
  const version = ++requestVersion;
  commandError();
  command = mobileRequest(action, body, "POST");
  updateControls();
  try {
    const status = await command;
    if (version === requestVersion) applyStatus(status);
  } catch (error) {
    if (version === requestVersion) commandError(error.message);
  } finally {
    command = undefined;
    updateControls();
  }
}

async function stop() {
  if (stopping) return;
  stopping = true;
  ++requestVersion;
  const pendingStart = command;
  commandError();
  updateControls();
  try {
    let results = await Promise.allSettled([mobileRequest("stop", undefined, "POST"), pendingStart]);
    if (pendingStart) {
      // A start request still in flight may be accepted after the first stop.
      results = await Promise.allSettled([mobileRequest("stop", undefined, "POST")]);
    }
    if (results[0].status === "rejected") throw results[0].reason;
    applyStatus(results[0].value);
  } catch (error) {
    commandError(`停车指令未确认。${error.message}`);
  } finally {
    stopping = false;
    updateControls();
  }
}

byId("mobile-survey").addEventListener("click", () => runCommand("survey"));
byId("mobile-return").addEventListener("click", () => runCommand("return"));
roadSelect.addEventListener("change", updateRoadLabel);
roadToggle.addEventListener("click", toggleRoad);
stopButton.addEventListener("click", stop);
byId("mobile-find-form").addEventListener("submit", (event) => {
  event.preventDefault();
  const text = query.value.trim();
  if (text) runCommand("find", { text });
  else query.focus();
});

pollStatus();
