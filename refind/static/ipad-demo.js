(() => {
  "use strict";
  const el = id => document.getElementById(id);
  let context, auto, live, demoOwner = "", motionPending = false;
  let busy = false, polling = false, revision = 0, connected = false, frameId = null;
  const markKey = () => "refind.demo.closed." + (context?.table_id || "_");
  const localHost = ["127.0.0.1", "localhost", "[::1]"].includes(location.hostname);
  document.querySelectorAll("[data-local-only]").forEach(link => { link.hidden = !localHost; });

  async function api(path, body) {
    const options = {cache:"no-store", headers:{"X-ReFind-iPad":"1"}};
    if (body !== undefined) {
      options.method = "POST";
      if (body instanceof FormData) options.body = body;
      else {
        options.headers["Content-Type"] = "application/json";
        options.body = JSON.stringify(body);
      }
    }
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), body === undefined ? 3500 : 12000);
    try {
      const response = await fetch(path, {...options, signal: controller.signal});
      const result = await response.json();
      if (!response.ok || result.ok === false) throw Error(result.detail || "请求失败，请检查工作台连接");
      return result;
    } catch (error) {
      if (error.name === "AbortError") throw Error("工作台响应超时，请检查连接。");
      if (error instanceof TypeError) throw Error("无法连接 Windows 工作台，请检查局域网连接。");
      throw error;
    } finally { clearTimeout(timer); }
  }

  function render() {
    const occupied = context?.occupied || auto?.active;
    const hw = live?.actuator;
    const idle = connected && hw?.online && context?.owner === "server" && !hw.moving && !busy && !occupied;
    const validRange = hw?.ultrasonic_state === "OK" && Number.isFinite(hw.distance_mm) &&
      Number.isFinite(hw.sample_age_ms) && hw.sample_age_ms >= 0 && hw.sample_age_ms <= 350;
    el("mark").disabled = !context;
    document.querySelectorAll("[data-dir]").forEach(button => {
      button.disabled = !idle || (button.dataset.dir === "forward" && (!validRange || hw.distance_mm <= 150));
    });
    const reason = !connected ? "等待工作台连接。" : !hw?.online ? "请开启 QT2595，等待机器人连接。" :
      context?.owner !== "server" ? "请在手动与标定中切换至 Windows 蓝牙控制。" :
      hw.firmware !== "OUT13_PERIPHERALS_11" ? "请连接使用 FW11 的 QT2595。" :
      hw.timed !== 1 ? "等待板端确认计时行驶能力。" :
      !live?.camera?.online ? "等待车头摄像头上线。" : !live?.model_configured ? "请在 Windows 配置识别服务密钥。" :
      !el("ready").checked ? "请先确认演示摆位和桌沿条件。" : "";
    el("start").disabled = !idle || !!reason;
    el("ready").disabled = !!occupied || busy;
    const demo = auto?.table_id === context?.table_id ? auto : null;
    const progress = [demo?.detail, demo?.active ? "" : reason || (occupied ? "已有任务运行中。" : "准备就绪。")].filter(Boolean).join(" ");
    if (el("progress").textContent !== progress) el("progress").textContent = progress;
    const stage = demo?.phase === "completed" ? 3 : demo?.demo_stage;
    [...el("stages").children].forEach((item,i) => {
      if (i === stage) item.setAttribute("aria-current","step"); else item.removeAttribute("aria-current");
    });
    el("distance").textContent = connected && hw?.online && validRange
      ? "前方 " + (hw.distance_mm / 10).toFixed(1) + " cm" : "前方测距暂不可用";
    if (!connected || !live?.camera?.online) {
      frameId = null;
      el("demo-camera-label").textContent = !connected ? "等待工作台连接" : live?.camera?.paused ? "接近中暂停取景" : "摄像头离线";
      el("frame").hidden = true;
      el("camera-note").hidden = false;
    } else if (frameId !== live.frame_id) {
      frameId = live.frame_id;
      el("frame").src = "/api/frame.jpg?id=" + encodeURIComponent(frameId);
    }
  }

  async function poll() {
    if (polling || document.hidden) return;
    polling = true;
    const token = revision;
    try {
      const [s, l] = await Promise.all([api("/api/earbud-demo/status?session=" + demoOwner), api("/api/status")]);
      if (token !== revision || busy) return;
      if (!context || context.table_id !== s.table_id) {
        el("ready").checked = false;
        context = s;
        try { el("mark").checked = localStorage.getItem(markKey()) === "1"; }
        catch { el("mark").checked = false; }
        el("manual-feedback").textContent = "";
      }
      if (!connected) el("error").textContent = "";
      connected = true;
      context = s; auto = s.job; live = l;
      render();
    } catch (error) {
      connected = false;
      el("ready").checked = false;
      el("error").textContent = error.message;
      render();
    } finally { polling = false; }
  }
  async function action(fn) {
    if (busy) return;
    busy = true; revision++; render(); el("error").textContent = "";
    try { await fn(); } catch (error) { el("error").textContent = error.message; }
    finally { busy = false; revision++; render(); await poll(); }
  }
  el("mark").onchange = () => {
    try { localStorage.setItem(markKey(), el("mark").checked ? "1" : "0"); } catch {}
  };
  document.querySelectorAll("[data-dir]").forEach(button => {
    button.onclick = () => action(async () => {
      motionPending = true;
      el("manual-feedback").textContent = "";
      try {
        const result = await api("/api/teach/motion", {direction:button.dataset.dir, table_id:context.table_id});
        if (result.external_command) throw Error("请切换至 Windows 蓝牙控制");
        el("manual-feedback").textContent = button.textContent + "短步已完成";
      } finally { motionPending = false; }
    });
  });
  el("start").onclick = () => action(async () => {
    const form = new FormData();
    if (context.table_id) form.set("table_id", context.table_id);
    form.set("operator_confirmed", String(el("ready").checked));
    el("ready").checked = false;
    auto = (await api("/api/earbud-demo/start", form)).job;
    demoOwner = auto.id;
  });
  el("stop").onclick = async () => {
    el("error").textContent = "正在请求停车…";
    try { await api("/api/teach/stop", {}); await poll(); el("error").textContent = "停车请求已处理。"; }
    catch (error) { el("error").textContent = error.message; }
  };
  function leave() {
    if ((auto?.active && auto.id === demoOwner) || motionPending)
      fetch("/api/teach/stop", {method:"POST", keepalive:true,
        headers:{"Content-Type":"application/json","X-ReFind-iPad":"1"},body:"{}"}).catch(() => {});
  }
  document.addEventListener("visibilitychange", () => { if (document.hidden) leave(); else poll(); });
  window.addEventListener("pagehide", leave);
  el("ready").oninput = render;
  el("frame").onload = () => {
    if (connected && live?.camera?.online && frameId !== null) { el("frame").hidden = false; el("camera-note").hidden = true; }
  };
  el("frame").onerror = () => {
    frameId = null; el("frame").hidden = true; el("camera-note").hidden = false;
    el("demo-camera-label").textContent = "正在重新读取图像";
  };
  async function initialize() {
    try {
      const token = new URLSearchParams(location.hash.slice(1)).get("pair");
      if (token) {
        await api("/api/ipad/pair", {token});
        history.replaceState(null, "", location.pathname);
      }
      if (!(await api("/api/ipad/session")).paired) throw Error("请用本次 iPad 配对链接打开工作台，再进入演示页。");
      await poll(); setInterval(poll,1000);
    } catch (error) { el("error").textContent = error.message; }
  }
  initialize();
})();
