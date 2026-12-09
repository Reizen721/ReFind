(() => {
  "use strict";
  const KEY = "refind.lang";
  const params = new URLSearchParams(location.search);
  const queryLang = params.get("lang");
  let lang = "zh";
  if (queryLang === "en" || queryLang === "zh") {
    lang = queryLang;
    try { localStorage.setItem(KEY, lang); } catch (_) {}
  } else {
    try {
      const saved = localStorage.getItem(KEY);
      if (saved === "en" || saved === "zh") lang = saved;
    } catch (_) {}
  }
  const isEn = () => lang === "en";

  const EXACT = new Map([
    // Shared header & nav
    ["跳至主内容", "Skip to main content"],
    ["跳至演示", "Skip to demo"],
    ["寻物工作台", "Search Workbench"],
    ["场景演示", "Detour Demo"],
    ["物品档案", "Item Archive"],
    ["设备调试", "Hardware Debug"],
    ["停车", "STOP"],

    // Control page title, tabs, device strip
    ["六组环扫寻物", "Six-Group Sweep Search"],
    ["先观察车头前方，再逐组左转寻找。对准目标后前进，前方达到 15 cm 时停车。", "Inspect ahead first, then sweep left group by group. Align with the target, advance, and stop at 15 cm."],
    ["正在连接工作台", "Connecting workbench"],
    ["工作台在线", "Workbench Online"],
    ["工作台连接中断", "Connection Lost"],
    ["尚未连接", "Not Connected"],
    ["自动寻物", "Auto Search"],
    ["桌面地图", "Table Map"],
    ["手动与标定", "Manual & Calibration"],
    ["机器人", "Robot"],
    ["车载相机", "Camera"],
    ["前方测距", "Sonar Range"],
    ["读取中", "Loading"],
    ["已连接", "Connected"],
    ["未连接", "Disconnected"],
    ["未知", "Unknown"],
    ["在线", "Online"],
    ["离线", "Offline"],
    ["接近中暂停", "Paused on approach"],
    ["暂无读数", "No reading"],

    // Search form & auto search
    ["要找什么物品？", "What are you looking for?"],
    ["可填写描述、上传参考图，或同时使用两者。图片上限 8 MiB。", "Describe the item, attach a reference photo, or both (up to 8 MiB)."],
    ["附一张参考图", "Attach reference photo"],
    ["移除参考图", "Remove photo"],
    ["仅观察当前画面", "Inspect current frame only"],
    ["尚未开始", "Idle"],
    ["自动任务通过 Windows 蓝牙运行。启动后无需逐步确认，可随时停车。", "Runs over desktop Bluetooth without step prompts; press STOP anytime."],
    ["我会在旁看护小车，已确认远离桌沿。本次环扫不使用地图限位。", "I will watch the robot and keep it clear of table edges (open-table sweep)."],
    ["开始六组环扫寻物", "Start 6-Group Sweep"],
    ["停止自动寻物", "Stop Auto Search"],
    ["寻物观察记录", "Sweep Observation Log"],
    ["尚未选定观察方向。", "No target heading selected yet."],
    ["先观察初始朝向；找到即确认并前进，不等待转完一圈。", "Checks initial heading first; confirms and approaches immediately on detection."],
    ["尚无本次观察结果。", "No observations recorded yet."],
    ["已就绪，可以开始寻物。", "Ready to start autonomous search."],
    ["请先确认场地安全后开始。", "Confirm table-edge safety above to start."],
    ["请填写目标描述或上传一张参考图。", "Enter an item description or attach a photo."],
    ["等待 Windows 工作台连接。", "Waiting for workbench connection."],

    // Camera panel & observation box
    ["车载视野", "Onboard Camera"],
    ["等待首帧", "Waiting for frame"],
    ["正在等待车载相机", "Waiting for onboard camera"],
    ["收到新帧后会自动显示画面。", "Live view appears automatically once frames arrive."],
    ["重新检查", "Recheck"],
    ["正在检查…", "Checking…"],
    ["等待读取图片", "Waiting for frame metadata"],
    ["等待方向信息", "Waiting for orientation"],
    ["采样信息", "Sampling details"],
    ["正在读取采样设置。", "Loading sampling configuration."],
    ["还没有本次观察", "No active inspection"],
    ["观察不会启动车轮。结果过期或连接中断后，需要重新观察。", "Inspection never moves the wheels. Re-inspect if frames expire or drop."],
    ["确认前方安全，短步前进", "Confirm path clear & step forward"],
    ["摄像头离线", "Camera Offline"],
    ["暂无实时画面", "No live frame available"],
    ["当前配置：正向 · 已旋转 180°", "Orientation: Normal · Rotated 180°"],
    ["观察结果已失效", "Observation cleared"],
    ["观察结果已过期", "Observation expired"],
    ["请重新观察后再确认短步。", "Re-inspect before confirming a step."],

    // Surface survey & map panel
    ["桌面地图与覆盖寻物", "Table Map & Coverage Search"],
    ["选择或新建桌面", "Select or create table"],
    ["一 · 两秒直线测速", "1 · Two-second speed check"],
    ["开始两秒测速", "Run 2 s speed test"],
    ["当前桌面尚无测速数据。", "No speed measurement on this table yet."],
    ["二 · 沿桌边记录四角", "2 · Record four corners"],
    ["记录起点", "Mark start corner"],
    ["左转", "Left"],
    ["前进", "Forward"],
    ["右转", "Right"],
    ["后退", "Backward"],
    ["三 · 规划路线并寻物", "3 · Plan route & search"],
    ["记录四边并完成测速后，即可按地图寻物。", "Record all four corners and run the speed check before path planning."],
    ["预览路线", "Preview route"],
    ["开始覆盖寻物", "Start coverage search"],
    ["桌面示教参考", "Table Schematic"],
    ["重新读取", "Reload"],
    ["当前桌面", "Active table"],
    ["尚未创建桌面", "No table created"],
    ["新建桌面", "New table"],
    ["桌面名称", "Table name"],
    ["保存名称与边界", "Save name & boundary"],
    ["开始标边界", "Draw boundary"],
    ["撤销点", "Undo point"],
    ["闭合边界", "Close loop"],
    ["手选参考点", "Reference point"],
    ["示意图 · 无实时定位", "Schematic only · No live localization"],
    ["先创建桌面。边界和手选点都不会改变小车位置。", "Create a table first. Reference marks do not move the robot."],
    ["尚未标定每步距离 · 图上无实物比例", "Step distance uncalibrated · Schematic not to scale"],
    ["照片标记名称", "Snapshot label"],
    ["标记类型", "Marker type"],
    ["当前视角", "Current view"],
    ["边界参考", "Boundary ref"],
    ["保存当前照片标记", "Save snapshot mark"],
    ["还没有照片标记", "No snapshot marks yet"],

    // Drive & calibration panel
    ["人工短步示教", "Manual Step Control"],
    ["等待硬件反馈", "Waiting for hardware"],
    ["硬件反馈在线", "Hardware Online"],
    ["硬件尚未就绪", "Hardware Not Ready"],
    ["经 Windows 蓝牙控制", "Controlled via Windows BLE"],
    ["连接 iPad 蓝牙", "Connect iPad BLE"],
    ["归还 Windows 控制", "Return to Windows"],
    ["改由 Windows 控制", "Switch to Windows"],
    ["速度与转角标定", "Speed & Turn Calibration"],
    ["请选择桌面", "Select a table"],
    ["轮径（mm）", "Wheel dia. (mm)"],
    ["轮距（mm）", "Track width (mm)"],
    ["尺寸来源", "Source"],
    ["用户实测输入", "User measured"],
    ["保存本桌尺寸", "Save geometry"],
    ["直线速度", "Linear Speed"],
    ["短步次数", "Step count"],
    ["每段采样数", "Samples/step"],
    ["确认条件，开始 3 次短步标定", "Confirm & run 3 calibration steps"],
    ["取消速度标定", "Cancel calibration"],
    ["未开始，本页不会自动进行标定。", "Idle — calibration only starts on demand."],
    ["每步实测记录", "Measured Step Log"],
    ["步次", "Step"],
    ["前距 mm", "Before mm"],
    ["后距 mm", "After mm"],
    ["位移 mm", "Delta mm"],
    ["耗时 ms", "Time ms"],
    ["当前桌面没有实测样本", "No calibration samples on this table"],
    ["每步平均距离", "Mean step distance"],
    ["平均速度（含中位停顿）", "Effective speed"],
    ["轮角速度 / 转速", "Wheel omega / RPM"],
    ["未标定", "Uncalibrated"],
    ["人工转角确认", "Manual Turn Calibration"],
    ["本次转向", "Turn direction"],
    ["开始人工转角记录", "Start turn log"],
    ["取消转角记录", "Cancel turn log"],
    ["尚无正在进行的转角记录", "No active turn log"],
    ["实测总角度（°）", "Measured angle (°)"],
    ["测量方法", "Method"],
    ["保存本方向实测转角", "Save turn calibration"],
    ["左转：尚无人工实测确认", "Left turn: uncalibrated"],
    ["右转：尚无人工实测确认", "Right turn: uncalibrated"],
    ["几何预计：等待本桌距离标定数据。", "Kinematic estimate: waiting for linear calibration."],
    ["操作记录", "Action Log"],
    ["仅记录动作与回执", "Commands and hardware receipts"],
    ["尚无本次操作记录", "No actions recorded yet"],
    ["等待连接", "Waiting for connection"],

    // Demo page
    ["绕过纸巾，找到耳机盒", "Detour Past Tissue Box to Earbud Case"],
    ["车头朝向蓝色纸巾包，把白色耳机盒放在纸巾后方，左侧留出绕行空间。", "Point the robot at the tissue pack with the white earbud case behind it and clearance on the left."],
    ["车头画面", "Front Camera"],
    ["正在读取超声波", "Reading sonar"],
    ["手动调试", "Manual Jog"],
    ["我确认已闭合（可选）", "Boundary closed (optional)"],
    ["演示路线", "Detour Sequence"],
    ["直行接近纸巾包，到 15 cm 停车", "Drive toward the tissue pack and stop at 15 cm"],
    ["左转约 90°，侧向行驶 2.6 秒，再右转约 90°，向前绕过纸巾", "Turn left ~90°, strafe past for 2.6 s, turn right ~90°, and clear obstacle"],
    ["原地顺时针扫描，每次右转后停车识别，看到白色耳机盒后对准", "Rotate clockwise in place, pausing after each step to spot and center the earbud case"],
    ["沿耳机盒方向前进。超声波测到 15 cm 内立即停车，复核距离后鸣响。", "Advance toward the earbud case; stop immediately within 15 cm and beep after recheck."],
    ["小车已按场景摆好，左侧通道畅通，我会看护桌沿。", "Robot positioned, left detour lane clear, and I will supervise table edges."],
    ["开始演示", "Start Detour Demo"],
    ["接近中暂停取景", "Stream paused on approach"],
    ["前方测距暂不可用", "Sonar unavailable"],
    ["请先确认演示摆位和桌沿条件。", "Confirm placement and table-edge safety to begin."],
    ["准备就绪。", "Ready to start."],
    ["等待工作台连接。", "Waiting for workbench connection."],
    ["等待工作台连接", "Waiting for workbench"],
    ["请开启 QT2595，等待机器人连接。", "Power on controller and wait for connection."],
    ["请连接使用 FW11 的 QT2595。", "Connect controller with matching peripheral firmware."],
    ["请接通 QT2595 电源，等待机器人连接。", "Power on controller and wait for connection."],
    ["请连接使用 FW11 外设固件的 QT2595。", "Connect controller with matching peripheral firmware."],
    ["请接通车载相机，等待实时画面恢复。", "Power on onboard camera and wait for live frames."],
    ["等待车头摄像头上线。", "Waiting for onboard camera."],
    ["定时采样，可识别", "Periodic sampling ready"],
    ["画面就绪，可识别", "Frame ready"],
    ["等待场景稳定", "Waiting for scene settle"],
    ["每 2 秒取新帧，不检查画面变化、抖动或曝光。", "Captures a fresh frame every 2 s without motion-blur gating."],
    ["每 1 秒取新帧，不检查画面变化、抖动或曝光。", "Captures a fresh frame every 1 s without motion-blur gating."]
  ]);

  const ATTRS = [
    ["#target-text", "placeholder", "例如：白色圆角耳机盒", "e.g., white rounded earbud case"],
    ["#table-name", "placeholder", "例如：工作桌 A", "e.g., Desk A"],
    ["#checkpoint-label", "placeholder", "例如：桌面左前角", "e.g., Front-left corner"],
    ["#measured-angle", "placeholder", "例如：42", "e.g., 42"],
    ["#turn-note", "placeholder", "例如：量角器与桌面基准线", "e.g., Protractor + tape baseline"],
    ["#surface-target", "placeholder", "描述物体，或选择参考图", "Describe object or attach photo"],
    ["nav[aria-label='工作台导航']", "aria-label", "工作台导航", "Workbench navigation"],
    ["nav[aria-label='工作区']", "aria-label", "工作区", "Workspace sections"],
    ["dl[aria-label='设备状态']", "aria-label", "设备状态", "Device telemetry"]
  ];

  const REGEX_MAP = [
    [/^前方\s+([\d.]+)\s+cm$/, (_, cm) => `Forward ${cm} cm`],
    [/^([\d.]+)\s+cm$/, (_, cm) => `${cm} cm`],
    [/^画面\s+(\S+)\s+·\s+约每\s+(\d+)\s+秒读取一次$/, (_, id, s) => `Frame ${id} · sampled ~every ${s} s`],
    [/^当前配置：(正向|镜像)(?:\s+·\s+已旋转\s+(\d+)°)?$/, (_, m, r) => `Orientation: ${m === "镜像" ? "Mirrored" : "Normal"}${r ? ` · Rotated ${r}°` : ""}`],
    [/^超声波：([\d.]+)\s+cm\s+·\s+(.*)$/, (_, cm, rest) => `Sonar: ${cm} cm · ${translateFragment(rest)}`],
    [/^超声波：(.*?)\s+·\s+(.*)$/, (_, st, rest) => `Sonar: ${translateFragment(st)} · ${translateFragment(rest)}`],
    [/^软件同步：板端停稳，等待新帧\s+·\s+运动代次\s+(\S+)$/, (_, ep) => `Sync: Chassis settled, awaiting fresh frame · Epoch #${ep}`],
    [/^(.*?)\s+·\s+(硬件在线|硬件未就绪)\s+·\s+无实时定位$/, (_, tbl, st) => `${tbl === "请选择桌面" ? "Select a table" : tbl} · ${st === "硬件在线" ? "Hardware Online" : "Hardware Not Ready"} · No live localization`],
    [/^第\s+(\d+)\s+轮第\s+(\d+)\s+组\s+·\s+(可见|未见目标|不确定)(?:\s+·\s+已找到)?$/, (_, r, i, st) => `Round ${r} Step ${i} · ${translateFragment(st)}${_.includes("已找到") ? " · Found" : ""}`]
  ];

  function translateFragment(text) {
    if (!text || !isEn()) return text;
    if (EXACT.has(text)) return EXACT.get(text);
    const frags = {
      "满足前进测距条件": "Forward clearance OK",
      "无有效测距": "No valid range",
      "测距已过期": "Stale reading",
      "无回波": "No echo",
      "等待测量": "Measuring",
      "超出范围": "Out of range",
      "可见": "Visible",
      "未见目标": "Not visible",
      "不确定": "Uncertain",
      "前景进已阻止：无有效测距": "Forward blocked: no range"
    };
    if (frags[text]) return frags[text];
    if (text.startsWith("前进已阻止：")) return "Forward blocked: " + (frags[text.slice(6)] || text.slice(6));
    return text;
  }

  function t(zhText) {
    if (!isEn() || typeof zhText !== "string") return zhText;
    const trimmed = zhText.trim();
    if (EXACT.has(trimmed)) return EXACT.get(trimmed);
    for (const [rx, fn] of REGEX_MAP) {
      const m = trimmed.match(rx);
      if (m) return fn(...m);
    }
    return translateFragment(trimmed);
  }

  function translateSubtree(root) {
    if (!isEn() || !root) return;
    const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT, null);
    let node;
    while ((node = walker.nextNode())) {
      const parent = node.parentElement;
      if (!parent || parent.closest("[data-no-i18n]")) continue;
      const raw = node.nodeValue;
      const trimmed = raw.trim();
      if (!trimmed) continue;
      const out = t(trimmed);
      if (out !== trimmed) {
        node.nodeValue = raw.replace(trimmed, out);
      }
    }
    for (const [sel, attr, zh, en] of ATTRS) {
      const el = document.querySelector(sel);
      if (el && el.getAttribute(attr) === zh) el.setAttribute(attr, en);
    }
  }

  function mountToggle() {
    const header = document.querySelector(".control-header");
    if (!header || header.querySelector(".lang-switch")) return;
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "lang-switch";
    btn.dataset.noI18n = "1";
    btn.setAttribute("aria-label", isEn() ? "Switch language to Chinese" : "Switch language to English");
    btn.textContent = isEn() ? "中文 / EN" : "EN / 中文";
    btn.onclick = () => {
      const next = isEn() ? "zh" : "en";
      try { localStorage.setItem(KEY, next); } catch (_) {}
      const url = new URL(location.href);
      url.searchParams.set("lang", next);
      location.href = url.toString();
    };
    const stopBtn = header.querySelector(".stop-button");
    header.insertBefore(btn, stopBtn || null);
  }

  function init() {
    document.documentElement.lang = isEn() ? "en" : "zh-CN";
    mountToggle();
    if (!isEn()) return;
    document.title = document.title.includes("纸巾")
      ? "Detour Demo · ReFind"
      : "ReFind · Six-Group Sweep Search";
    translateSubtree(document.body);
    let mutating = false;
    const observer = new MutationObserver(() => {
      if (mutating) return;
      mutating = true;
      try { translateSubtree(document.body); }
      finally { mutating = false; }
    });
    observer.observe(document.body, { childList: true, characterData: true, subtree: true });
  }

  window.refindI18n = { lang, isEn, t, translateSubtree };
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init, { once: true });
  } else {
    init();
  }
})();
