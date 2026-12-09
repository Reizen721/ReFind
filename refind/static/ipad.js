"use strict";

const element = (id) => document.getElementById(id);
const missionLabels = { idle: "待命", surveying: "正在巡查", searching: "正在寻找", returning: "正在归位", complete: "已完成", stopped: "已停车", error: "任务异常" };
const resultLabels = {
  pending: ["待查找", ""], searching: ["查找中", ""], found: ["已确认", "good"],
  not_found: ["未确认", "bad"], uncertain: ["不确定", "waiting"], last_seen: ["上次见到", "waiting"],
  unreachable: ["无法到达", "bad"],
};
const moving = new Set(["surveying", "searching", "returning"]);
const dateFormat = new Intl.DateTimeFormat("zh-CN", {dateStyle: "short", timeStyle: "short"});
const searchField = element("query");
const stopButtons = [element("stop-button"), element("evidence-stop")];
const commandButtons = ["find-button", "survey-button", "return-button"].map(element);
const layers = ["map-edges", "map-route", "map-places", "map-robot", "map-scale"].map(element);
const dialog = element("evidence-dialog");
const selection = new Set();
let catalog = [];
let paired = false;
let connected = false;
let pairing = false;
let stoppedPending = false;
let startupPromise;
let actionPromise;
let status;
let pollTimer;
let pollEpoch = 0;
let mapKey;
let drawKey;
let geometry;
let resultKey;
let photoUrl = "";
let photoSource = "";
let photoRequested = 0;
let liveFrameRetryAt = 0;
let displayingLiveFrame = false;

function text(node, content) {
  if (node.textContent !== content) node.textContent = content;
}

function pill(node, label, tone = "") {
  text(node, label);
  node.dataset.tone = tone;
}

function connection(label, tone) {
  const node = element("connection");
  text(node.lastElementChild, label);
  node.dataset.tone = tone;
}

function notice(message, error = false) {
  const node = element("command-note");
  text(node, message);
  node.dataset.error = String(error);
}

function syncControls() {
  const ready = connected && status?.enabled && !actionPromise && !stoppedPending && !moving.has(status.state);
  commandButtons.forEach((button) => { button.disabled = !ready; });
  stopButtons.forEach((button) => {
    button.disabled = !paired || !status?.enabled || stoppedPending;
    text(button.lastChild, stoppedPending ? "停车中…" : "停车");
  });
}

async function request(path, options = {}) {
  const { method = "GET", body, timeout = method === "GET" ? 3500 : 6800 } = options;
  const controller = new AbortController();
  const timer = window.setTimeout(() => controller.abort(), timeout);
  const headers = method === "POST" ? { "X-ReFind-iPad": "1" } : {};
  if (body !== undefined) headers["Content-Type"] = "application/json";
  try {
    const response = await fetch(path, {
      method, headers, credentials: "same-origin", cache: "no-store", signal: controller.signal,
      body: body === undefined ? undefined : JSON.stringify(body),
    });
    const responseBody = await response.json().catch(() => null);
    if (!response.ok || !responseBody) {
      const error = new Error(typeof responseBody?.detail === "string" ? responseBody.detail : `服务器返回 ${response.status}。`);
      error.status = response.status;
      throw error;
    }
    return responseBody;
  } catch (error) {
    if (controller.signal.aborted) throw new Error("连接超时，请检查电脑上的 ReFind 是否运行。");
    throw error;
  } finally {
    window.clearTimeout(timer);
  }
}

function showPair(message) {
  paired = false;
  connected = false;
  ++pollEpoch;
  window.clearTimeout(pollTimer);
  element("loading-panel").hidden = true;
  element("dashboard").hidden = true;
  element("app-mode").hidden = true;
  element("pair-panel").hidden = false;
  const error = element("pair-error");
  text(error, message || "");
  error.hidden = !message;
  connection("等待配对", "waiting");
  syncControls();
}

function showDashboard() {
  paired = true;
  element("loading-panel").hidden = true;
  element("pair-panel").hidden = true;
  element("dashboard").hidden = false;
  connection("正在连接", "waiting");
  void refreshCatalog();
  schedulePoll(0);
}

async function pair(token) {
  if (pairing) return;
  pairing = true;
  const button = element("pair-button");
  button.disabled = true;
  element("pair-error").hidden = true;
  connection("正在配对", "waiting");
  try {
    const result = await request("/api/ipad/pair", { method: "POST", body: { token } });
    if (result.paired !== true) throw new Error("配对未完成，请检查配对码。");
    element("pair-token").value = "";
    showDashboard();
  } catch (error) {
    showPair(error.message || "配对失败，请重新输入配对码。");
  } finally {
    button.disabled = false;
    pairing = false;
  }
}

async function initialize() {
  if (startupPromise) return;
  element("loading-panel").hidden = false;
  element("retry-connection").hidden = true;
  const message = element("loading-message");
  text(message, "正在确认这台 iPad 的连接状态。");
  connection("正在连接", "waiting");
  startupPromise = request("/api/ipad/session");
  try {
    const session = await startupPromise;
    const token = fragmentToken;
    fragmentToken = null;
    if (session.paired) showDashboard();
    else if (token) await pair(token);
    else showPair();
  } catch (error) {
    connection("连接中断", "bad");
    text(message, error.message || "暂时无法连接电脑。");
    element("retry-connection").hidden = false;
  } finally {
    startupPromise = undefined;
  }
}

function credentialsExpired(error) {
  if (error.status !== 401 && error.status !== 403) return false;
  // Check the session so a forbidden action can still surface its own reason.
  void request("/api/ipad/session").then((session) => {
    if (!session.paired) showPair("配对已失效，请重新配对。");
  }).catch(() => {});
  return error.status === 401;
}

async function refreshCatalog() {
  try {
    const items = await request("/api/items");
    if (!paired || !Array.isArray(items)) return;
    if (JSON.stringify(items.map(({id, name}) => [id, name])) === JSON.stringify(catalog.map(({id, name}) => [id, name]))) return;
    catalog = items.filter((item) => typeof item.name === "string" && typeof item.id === "string");
    const container = element("catalog");
    container.hidden = !catalog.length;
    container.replaceChildren(...catalog.map((item) => {
      const chip = document.createElement("button");
      chip.className = "chip";
      chip.type = "button";
      chip.setAttribute("aria-pressed", String(selection.has(item.id)));
      chip.textContent = item.name;
      chip.addEventListener("click", () => {
        if (selection.has(item.id)) selection.delete(item.id);
        else selection.add(item.id);
        chip.setAttribute("aria-pressed", String(selection.has(item.id)));
      });
      return chip;
    }));
  } catch (error) {
    credentialsExpired(error);
  }
}

function statusView(next) {
  status = next;
  connected = true;
  connection("已连接", "good");
  const mode = element("app-mode");
  mode.hidden = false;
  pill(mode, !next.enabled ? "未启用" : next.mode === "hardware" ? "实车" : "模拟运行", next.enabled ? next.mode === "hardware" ? "good" : "waiting" : "");
  text(element("mission-state"), missionLabels[next.state] || "等待状态");
  text(element("mission-message"), next.message || "");
  element("mission").dataset.state = next.state || "";
  const location = next.map?.waypoints?.find((point) => point.id === next.current_waypoint);
  element("current-waypoint").hidden = !location;
  text(element("current-waypoint"), location ? location.label || location.id : "");
  const pose = asPoint(next.pose);
  pill(element("localization"), next.localized ? "定位有效" : "等待定位", next.localized ? "good" : "");
  text(element("map-position"), pose ? `X ${pose.x.toFixed(2)} · Y ${pose.y.toFixed(2)} m${Number.isFinite(pose.heading) ? ` · ${degrees(pose.heading)}°` : ""}` : "");
  renderMap(next, pose);
  renderResults(next);
  refreshFrame(next.frame_url, next.mode);
  syncControls();
}

function schedulePoll(delay) {
  window.clearTimeout(pollTimer);
  if (paired && !document.hidden) pollTimer = window.setTimeout(readStatus, delay);
}

async function readStatus() {
  if (!paired || document.hidden) return;
  if (actionPromise || stoppedPending) {
    schedulePoll(250);
    return;
  }
  const epoch = ++pollEpoch;
  try {
    const next = await request("/api/mobile/status");
    if (paired && epoch === pollEpoch) statusView(next);
  } catch (error) {
    if (paired && epoch === pollEpoch) {
      credentialsExpired(error);
      connected = false;
      connection("连接中断", "bad");
      pill(element("localization"), "等待刷新", "waiting");
      text(element("mission-state"), "连接中断");
      text(element("mission-message"), "正在尝试重新连接。");
      syncControls();
    }
  } finally {
    if (paired && epoch === pollEpoch) schedulePoll(connected ? moving.has(status?.state) ? 315 : 1000 : 1300);
  }
}

async function act(route, body) {
  if (!paired || !connected || actionPromise || stoppedPending || !status?.enabled || moving.has(status.state)) return;
  const epoch = ++pollEpoch;
  notice(route === "find" ? "正在提交寻物任务…" : "正在提交指令…");
  actionPromise = request(`/api/mobile/${route}`, { method: "POST", body });
  syncControls();
  try {
    const next = await actionPromise;
    if (epoch === pollEpoch) {
      statusView(next);
      notice("");
    }
  } catch (error) {
    if (epoch === pollEpoch) {
      credentialsExpired(error);
      notice(error.message || "指令未确认。", true);
    }
  } finally {
    actionPromise = undefined;
    syncControls();
    schedulePoll(180);
  }
}

async function stop() {
  if (!paired || !status?.enabled || stoppedPending) return;
  const pending = actionPromise;
  const epoch = ++pollEpoch;
  stoppedPending = true;
  notice("正在发送停车指令…");
  syncControls();
  try {
    let next;
    if (pending) {
      // A pending start may be accepted after the first stop. Send stop again once it resolves.
      await Promise.allSettled([request("/api/mobile/stop", { method: "POST" }), pending]);
    }
    next = await request("/api/mobile/stop", { method: "POST" });
    if (epoch === pollEpoch) {
      statusView(next);
      if (next.stop_confirmed) notice("已收到停车确认。");
      else notice(next.message || "停车未收到设备回执。", true);
    }
  } catch (error) {
    if (epoch === pollEpoch) {
      credentialsExpired(error);
      notice(`停车未确认。${error.message || "请检查电脑连接。"}`, true);
    }
  } finally {
    stoppedPending = false;
    syncControls();
    schedulePoll(160);
  }
}

function degrees(radians) {
  return (Math.round(radians * 180 / Math.PI) + 360) % 360;
}

function asPoint(value) {
  return Number.isFinite(value?.x) && Number.isFinite(value?.y) ? value : null;
}

function svg(tag, attributes, message) {
  const node = document.createElementNS("http://www.w3.org/2000/svg", tag);
  Object.entries(attributes).forEach(([name, value]) => node.setAttribute(name, String(value)));
  if (message !== undefined) node.textContent = message;
  return node;
}

function path(points, className) {
  return svg("polyline", { class: className, points: points.map(({x, y}) => `${x.toFixed(1)},${y.toFixed(1)}`).join(" ") });
}

function absoluteGeometry(map) {
  const key = JSON.stringify(map ?? null);
  if (key === mapKey) return;
  mapKey = key;
  drawKey = undefined;
  geometry = undefined;
  layers.forEach((layer) => layer.replaceChildren());
  const places = (map?.waypoints || []).filter(asPoint);
  element("map-empty").hidden = places.length > 0;
  if (!places.length) return;
  const byPlace = new Map(places.map((place) => [place.id, place]));
  const edges = (map.edges || []).flatMap((edge) => {
    const start = byPlace.get(edge.start);
    const goal = byPlace.get(edge.goal);
    return start && goal ? [{...edge, points: [start, ...(edge.points || []).filter(asPoint), goal]}] : [];
  });
  const all = [...places, ...edges.flatMap((edge) => edge.points)];
  const xmin = Math.min(...all.map((p) => p.x));
  const xmax = Math.max(...all.map((p) => p.x));
  const ymin = Math.min(...all.map((p) => p.y));
  const ymax = Math.max(...all.map((p) => p.y));
  const factor = Math.min(570 / Math.max(.4, xmax - xmin), 286 / Math.max(.4, ymax - ymin));
  const project = ({x, y}) => ({
    x: 360 + (x - (xmax + xmin) / 2) * factor,
    y: 204 - (y - (ymax + ymin) / 2) * factor,
  });
  geometry = { places, project, home: map.home };
  for (const edge of edges) {
    const points = edge.points.map(project);
    layers[0].append(path(points, edge.blocked ? "map-edge blocked" : "map-edge"));
    if (!edge.blocked) drawDirection(points);
  }
  element("blocked-legend").hidden = !edges.some((edge) => edge.blocked);
  const unit = [.1, .2, .5, 1, 2, 5, 10, 20, 50, 100].find((size) => size * factor >= 46);
  if (unit) {
    layers[4].append(svg("path", { d: `M 23 385 v 6 h ${unit * factor} v -6`, class: "map-ruler" }),
      svg("text", { x: 23, y: 381, class: "map-unit" }, `${unit} m`));
  }
}

function drawDirection(points) {
  const segment = points.slice(1).map((b, index) => {
    const a = points[index];
    return { a, b, length: Math.hypot(b.x - a.x, b.y - a.y) };
  }).reduce((best, candidate) => candidate.length > best.length ? candidate : best, { length: 0 });
  const { a, b, length } = segment;
  if (length < 24) return;
  const dx = (b.x - a.x) / length;
  const dy = (b.y - a.y) / length;
  const x = (a.x + b.x) / 2 - dy * 4;
  const y = (a.y + b.y) / 2 + dx * 4;
  layers[0].append(svg("line", {
    x1: x - 8 * dx, y1: y - 8 * dy, x2: x, y2: y, stroke: "#91aa9c", "marker-end": "url(#direction-arrow)",
  }));
}

function renderMap(next, pose) {
  absoluteGeometry(next.map);
  if (!geometry) return;
  const { places, project, home } = geometry;
  const seen = new Set([...(next.coverage || []), ...(next.visited || [])]);
  const goals = new Set((next.targets || []).map((target) => target.waypoint).filter(Boolean));
  const key = JSON.stringify([next.route, [...seen], [...goals], next.current_waypoint]);
  if (key !== drawKey) {
    drawKey = key;
    const route = (next.route || []).filter(asPoint);
    layers[1].replaceChildren();
    if (route.length > 1) layers[1].append(path(route.map(project), "map-route"));
    layers[2].replaceChildren(...places.map((place) => {
      const {x, y} = project(place);
      const group = svg("g", {});
      const isHome = place.id === home;
      const style = ["map-place", seen.has(place.id) ? "seen" : "", isHome ? "home" : "", goals.has(place.id) ? "goal" : ""].filter(Boolean).join(" ");
      if (place.id === next.current_waypoint) group.append(svg("circle", {cx: x, cy: y, r: 14, class: "map-current"}));
      group.append(isHome ? svg("rect", {x: x - 7, y: y - 7, width: 14, height: 14, rx: 2, class: style}) :
        svg("circle", {cx: x, cy: y, r: 6, class: style}));
      const atRight = x > 550;
      group.append(svg("text", {x: x + (atRight ? -11 : 11), y: y - 11, "text-anchor": atRight ? "end" : "start", class: "map-name"}, place.label || place.id));
      return group;
    }));
  }
  layers[3].replaceChildren();
  if (pose) {
    const {x, y} = project(pose);
    const angle = Number.isFinite(pose.heading) ? degrees(pose.heading) : 0;
    const vehicle = svg("g", {transform: `translate(${x} ${y}) rotate(${-angle})`, class: next.localized ? "" : "robot-uncertain"});
    vehicle.append(svg("circle", {cx: 0, cy: 0, r: 12, class: "robot"}));
    vehicle.append(svg("path", {d: "M8 0 -5 -5 -3 0 -5 5Z", class: "robot-heading"}));
    layers[3].append(vehicle);
  }
  text(element("map-description"), `场地包含 ${places.length} 个观察点，已观察 ${seen.size} 个。${pose ? `车辆位置 ${pose.x.toFixed(2)}、${pose.y.toFixed(2)} 米。` : "等待车辆定位。"}`);
}

function sameOriginUrl(raw) {
  if (typeof raw !== "string" || !raw) return null;
  try {
    const url = new URL(raw, window.location.href);
    return url.origin === window.location.origin && ["http:", "https:"].includes(url.protocol) ? url : null;
  } catch {
    return null;
  }
}

function showEvidence(url, title, caption) {
  if (!url || dialog.open) return;
  text(element("evidence-title"), title);
  text(element("evidence-caption"), caption || "");
  element("evidence-image").src = String(url);
  if (typeof dialog.showModal === "function") dialog.showModal();
  else window.open(String(url), "_blank", "noopener");
}

function renderResults(next) {
  const targets = next.targets || [];
  const labels = new Map((next.map?.waypoints || []).map((point) => [point.id, point.label || point.id]));
  const key = JSON.stringify([targets, [...labels]]);
  if (key === resultKey) return;
  resultKey = key;
  const list = element("targets");
  const count = element("target-count");
  element("no-targets").hidden = targets.length > 0;
  list.hidden = count.hidden = !targets.length;
  text(count, `${targets.length} 件`);
  list.replaceChildren(...targets.map((target) => {
    const row = document.createElement("li");
    row.className = "target";
    const content = document.createElement("div");
    content.className = "target-content";
    const title = document.createElement("strong");
    title.textContent = target.label || target.id;
    const badge = document.createElement("span");
    badge.className = "pill";
    pill(badge, ...(resultLabels[target.status] || resultLabels.pending));
    content.append(title, badge);
    const date = new Date(target.seen_at || "");
    const location = labels.get(target.waypoint) || target.waypoint;
    const caption = [location, Number.isFinite(date.getTime()) ? dateFormat.format(date) : "", target.reason].filter(Boolean).join(" · ");
    if (caption) {
      const details = document.createElement("p");
      details.textContent = caption;
      content.append(details);
    }
    row.append(content);
    const url = sameOriginUrl(target.image_url);
    if (url) {
      const button = document.createElement("button");
      button.type = "button";
      button.className = "target-image";
      button.setAttribute("aria-label", `查看${title.textContent}的照片`);
      const image = document.createElement("img");
      image.alt = "";
      image.loading = "lazy";
      image.src = url.href;
      button.append(image);
      button.addEventListener("click", () => showEvidence(url, title.textContent, caption));
      row.append(button);
    }
    return row;
  }));
}

function refreshFrame(raw, mode) {
  if (document.hidden) return;
  const now = Date.now();
  const live = mode === "hardware" && now >= liveFrameRetryAt;
  const node = element("latest-frame");
  const url = sameOriginUrl(live ? "/api/frame.jpg" : raw);
  if (!url) {
    photoUrl = photoSource = "";
    node.removeAttribute("src");
    node.hidden = true;
    element("expand-frame").hidden = true;
    element("camera-empty").hidden = false;
    pill(element("camera-state"), "等待画面");
    return;
  }
  if (photoSource === url.href && now - photoRequested < 2100) return;
  displayingLiveFrame = live;
  photoSource = url.href;
  photoRequested = now;
  url.searchParams.set("preview", now);
  node.src = url.href;
}

element("pair-form").addEventListener("submit", (event) => {
  event.preventDefault();
  const token = element("pair-token").value.trim();
  if (token) void pair(token);
});
element("retry-connection").addEventListener("click", () => void initialize());
element("find-form").addEventListener("submit", (event) => {
  event.preventDefault();
  const entered = searchField.value.trim();
  const selected = catalog.filter((item) => selection.has(item.id) && !entered.includes(item.name)).map((item) => item.name);
  const query = [entered, ...selected].filter(Boolean).join("、");
  if (!query) {
    notice("请输入物品名称，或从已登记物品中选择。", true);
    searchField.focus();
    return;
  }
  if (query.length > 500) {
    notice("寻物指令最多 500 个字符。", true);
    return;
  }
  searchField.blur();
  void act("find", {text: query});
});
element("survey-button").addEventListener("click", () => void act("survey"));
element("return-button").addEventListener("click", () => void act("return"));
stopButtons.forEach((button) => button.addEventListener("click", () => {
  if (dialog.open) dialog.close();
  void stop();
}));
element("latest-frame").addEventListener("load", ({currentTarget: node}) => {
  if (!photoSource) return;
  photoUrl = node.src;
  node.hidden = false;
  element("camera-empty").hidden = true;
  element("expand-frame").hidden = false;
  pill(element("camera-state"), displayingLiveFrame ? "实时预览" : "最近观察", "good");
});
element("latest-frame").addEventListener("error", ({currentTarget: node}) => {
  if (displayingLiveFrame) liveFrameRetryAt = Date.now() + 8000;
  photoUrl = "";
  node.hidden = true;
  element("expand-frame").hidden = true;
  element("camera-empty").hidden = false;
  pill(element("camera-state"), "等待画面", "waiting");
});
element("expand-frame").addEventListener("click", () => showEvidence(sameOriginUrl(photoUrl), "车载视角", displayingLiveFrame ? "车载摄像头预览" : "最近一次观察的画面"));
element("close-evidence").addEventListener("click", () => dialog.close());
dialog.addEventListener("close", () => element("evidence-image").removeAttribute("src"));
document.addEventListener("visibilitychange", () => {
  if (paired && !document.hidden) {
    void refreshCatalog();
    schedulePoll(0);
  }
});
window.addEventListener("online", () => {
  if (paired) {
    void refreshCatalog();
    schedulePoll(0);
  } else if (!pairing) void initialize();
});
window.addEventListener("offline", () => {
  connected = false;
  connection("网络离线", "bad");
  syncControls();
});

let fragmentToken = null;
function readPairFragment() {
  const fragmentParams = new URLSearchParams(window.location.hash.slice(1));
  if (!fragmentParams.has("pair")) return false;
  fragmentToken = paired ? null : fragmentParams.get("pair");
  fragmentParams.delete("pair");
  const otherParams = fragmentParams.toString();
  window.history.replaceState(null, "", `${location.pathname}${location.search}${otherParams ? `#${otherParams}` : ""}`);
  return true;
}

window.addEventListener("hashchange", () => {
  if (readPairFragment() && !paired) void initialize();
});
readPairFragment();
void initialize();
