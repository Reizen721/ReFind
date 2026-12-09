"use strict";
const $ = (selector, root = document) => root.querySelector(selector);
const $$ = (selector, root = document) => Array.from(root.querySelectorAll(selector));
const zones = {left:"左区", center:"中区", right:"右区", idle:"待机", hidden:"移出 / 遮挡"};
const sources = {demo:"合成桌面", replay:"录像回放", video:"录像回放", usb:"USB 摄像头", http:"ESP32 摄像头"};
const pages = {desk:["寻物工作台","桌面观察"], items:["物品档案","物品管理"], history:["观察记录","视觉记忆"], calibration:["设备标定","设备管理"]};
const s = {page:"desk",items:[],status:null,history:[],question:null,result:null,querying:false,found:false,
  photos:[],crop:null,overlay:true,calDirty:false,calVersion:null,frameUrl:null,frameSize:null,
  polling:false,loadingFrame:false,refreshing:false,serverOnline:false,frameValid:false,moving:false,itemVersion:"",historyVersion:"",
  probeBusy:false,probeScene:null,probeExpires:0,snapshotBusy:false};
function element(tag, className, content) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (content !== undefined) node.textContent = content;
  return node;
}
function icon(id) {
  const ns = "http://www.w3.org/2000/svg";
  const svg = document.createElementNS(ns,"svg"), use = document.createElementNS(ns,"use");
  use.setAttribute("href","#i-" + id); svg.setAttribute("aria-hidden","true"); svg.append(use);
  return svg;
}
function button(label, className, fn, iconName) {
  const b = element("button",className); b.type = "button";
  if (iconName) b.append(icon(iconName)); b.append(document.createTextNode(label)); b.addEventListener("click", fn); return b;
}
function toast(message) {
  const box = $("#toast"); box.textContent = message; box.hidden = false;
  clearTimeout(toast.timer); toast.timer = setTimeout(() => {box.hidden = true;}, 4500);
}
async function api(path, options = {}) {
  const response = await fetch("/api/" + path,{cache:"no-store",...options});
  const data = await response.json().catch(() => ({}));
  if (!response.ok) {
    const detail = data.detail || data.message;
    throw new Error(Array.isArray(detail) ? detail.map(x=>x.msg).join("，") : (typeof detail === "string" ? detail : "请求失败（HTTP " + response.status + "）"));
  }
  return data;
}
function jsonCall(path, payload, method = "POST") {
  return api(path,{method,headers:{"Content-Type":"application/json"},body:JSON.stringify(payload)});
}
function timeText(iso, timeOnly = false) {
  const d = new Date(iso); if (!iso || Number.isNaN(d.valueOf())) return "时间未知";
  return (timeOnly ? "" : d.toLocaleDateString("zh-CN",{month:"2-digit",day:"2-digit"}) + " ") + d.toLocaleTimeString("zh-CN",{hour12:false,hour:"2-digit",minute:"2-digit",second:"2-digit"});
}
function sourceLabel(source) { return sources[source] || source || "未知来源"; }
function itemName(id) {return s.items.find(x=>x.id===id)?.name || id;}
function goPage() {
  const name = location.hash.slice(1); s.page = Object.hasOwn(pages,name) ? name : "desk";
  $$("[data-page]").forEach(x=>x.hidden = x.dataset.page !== s.page);
  $$("[data-nav]").forEach(x=>x.dataset.nav === s.page ? x.setAttribute("aria-current","page") : x.removeAttribute("aria-current"));
  $("#view-title").textContent = pages[s.page][0]; $("#crumb").textContent = pages[s.page][1];
  document.title = pages[s.page][0] + " · ReFind";
  if (s.page === "calibration" && !s.calDirty) loadCalibration().catch(e=>toast(e.message));
  if (s.page === "history") refreshData().catch(e=>toast(e.message));
  fitPlanes(); drawZones(); window.scrollTo(0,0);
}
function onlineChip(selector, device, role) {
  const n = $(selector); const online = Boolean(device?.online);
  n.textContent = online ? (role === "sim" ? "模拟" : "在线") : device?.configured && !device?.checked_at ? "待验证" : "离线";
  n.dataset.state = online ? (role === "sim" ? "sim" : "ok") : "off";
  n.title = String(device?.detail || "等待设备");
  n.parentElement.setAttribute("aria-label",n.parentElement.children[1].textContent + "，" + n.textContent + "，" + n.title);
}
function showQtSteamFeedback(device, online = device?.online) {
  const row = $("#qtsteam-feedback");
  row.hidden = !device || !Object.hasOwn(device, "ultrasonic_state");
  const peripherals = $("#qtsteam-peripheral-feedback");
  peripherals.hidden = !device || !Object.hasOwn(device, "feedback_state");
  if (!peripherals.hidden) {
    const lights = {STANDBY:"待机 · 黄灯", WORKING:"工作 · 蓝灯", FOUND:"找到 · 红灯"};
    $("#qtsteam-light").textContent = "灯 · " + (online ? lights[device.feedback_state] ?? "等待读取" : "未连接");
    $("#qtsteam-speaker").textContent = "扬声器 · " + (online ? device.speaker ? "正在播放" : "静音 / 空闲" : "未连接");
  }
  if (row.hidden) return;
  const wheelStates = {LOCKED:"轮组已锁定", ARMED:"轮组已就绪"};
  $("#qtsteam-lock").textContent = online ? "QTSTEAM 在线 · " + (wheelStates[device.lock_state] ?? "轮组状态未知") : "QTSTEAM 离线";
  const rangeStates = {NO_ECHO:"无回声", OUT_OF_RANGE:"超出量程", DISABLED:"未启用"};
  const distance = Number.isFinite(device.distance_mm) ? device.distance_mm : device.distance_cm * 10;
  let range = "等待读取";
  if (device.ultrasonic_state === "OK" && Number.isFinite(distance) && distance >= 0) {
    range = (distance / 10).toFixed(1) + " cm";
  } else {
    range = rangeStates[device.ultrasonic_state] ?? range;
  }
  $("#qtsteam-ultrasonic").textContent = "超声波 · " + (online ? range : "未连接");
}
function syncProbeButton() {
  $("#camera-recognize").disabled = !s.serverOnline || !s.status?.camera?.online || !s.status?.stable || s.status?.busy || s.probeBusy || s.snapshotBusy;
  syncSnapshotControls();
}
function syncSnapshotControls() {
  const snapshot = s.status?.snapshot;
  $("#camera-analyze-snapshot").disabled = !s.serverOnline || !snapshot?.available || s.status?.busy || s.probeBusy || s.snapshotBusy;
  $("#snapshot-availability").textContent = !s.serverOnline ? "工作台连接中断，恢复连接后可分析图片。"
    : snapshot?.available ? `最近图片拍摄于 ${timeText(snapshot.captured_at)}${Number.isFinite(snapshot.age_s) ? ` · ${Math.floor(snapshot.age_s)} 秒前` : ""}`
      : "暂无 60 秒内的可用图片，请等待相机成功采集。";
}
function expireProbe(message = "画面已更新，请重新识别。") {
  s.probeScene = null;
  s.probeExpires = 0;
  $("#camera-recognition-result").textContent = message;
}
function handleStatus(v) {
  const before = s.status; s.status=v; s.serverOnline = true;
  const demo=v.source==="demo", replay=["replay","video"].includes(v.source);
  const fakeActuator=v.actuator_mode==="sim", fakeModel=v.model_mode==="demo";
  const vehicle=v.actuator_mode==="qtsteam";
  const badge = $("#run-badge"); badge.textContent = demo ? "模拟演示" : replay ? "录像回放" : fakeModel ? "测试识别" : fakeActuator ? "实景 · 模拟指针" : vehicle ? "实景 · QTSTEAM" : "实景模式";
  badge.className = "badge " + ((demo || replay || fakeModel || fakeActuator)?"past":"valid");
  $("#demo-panel").hidden = !demo;
  $("#source-tag").textContent = sourceLabel(v.source) + " · " + (v.camera?.mirrored ? "镜像" : "正向（非镜像）") + (v.vision_strategy?.rotation_degrees ? ` · 已旋转 ${v.vision_strategy.rotation_degrees}°` : "");
  $("#test-mode").textContent = fakeActuator ? "模拟执行器" : vehicle ? "QTSTEAM 小车" : "实体执行器";
  $("#cal-source").textContent = sourceLabel(v.source) + " · " + (fakeActuator ? "模拟指针" : vehicle ? "QTSTEAM 小车" : "实体指针");
  $("#test-directions").hidden = vehicle;
  onlineChip("#cam-state",v.camera,demo || replay ? "sim":"real");
  onlineChip("#model-state",v.model,fakeModel ? "sim":"real");
  $("#actuator-label").textContent = vehicle ? "QTSTEAM" : "指针控制";
  onlineChip("#servo-state",v.actuator,fakeActuator ? "sim":"real");
  showQtSteamFeedback(vehicle ? v.actuator : null);
  const distance = v.actuator?.distance_cm;
  const measured = !fakeActuator && v.actuator?.online && Number.isFinite(distance) && distance > 0;
  $("#distance-readout").hidden = !measured || !$("#qtsteam-feedback").hidden;
  if (measured) {
    $("#distance-value").textContent = Math.round(distance) + " cm";
    const previous = before?.actuator;
    if (previous?.online && previous.boot_id === v.actuator.boot_id &&
        Number.isInteger(previous.proximity_event) && v.actuator.proximity_event > previous.proximity_event)
      toast("检测到桌前距离变化。可重新观察桌面。");
  }
  $("#stability").textContent = !v.camera?.online ? "采集离线" : v.busy ? "识别中" : v.vision_strategy?.ignore_scene_changes ? "定时采样，不检查画面变化" : v.stable ? "画面稳定" : "等待画面稳定";
  $("#scene-dot").classList.toggle("online",Boolean(v.stable && v.camera?.online));
  const fps = v.camera?.fps;
  $("#frame-label").textContent = "主机采样 " + (Number.isFinite(fps) ? fps.toFixed(1) : "—") + " FPS  /  FRAME " + (v.frame_id ?? "—");
  $("#camera-probe").hidden = fakeModel;
  $("#camera-snapshot").hidden = fakeModel;
  syncProbeButton();
  if (s.probeScene !== null && (!v.camera?.online || !v.stable || s.probeScene !== v.scene_version || Date.now() >= s.probeExpires)) {
    expireProbe(v.camera?.online ? "画面或识别有效期已更新，请重新识别。" : "相机已离线，请恢复画面后重新识别。");
  }
  const issues = [["摄像头",v.camera],["识别模型",v.model],[vehicle ? "QTSTEAM" : "指针",v.actuator]].filter(x=>x[1] && !x[1].online);
  const notice=$("#connection-notice"); notice.hidden = !issues.length;
  if(issues.length) notice.textContent=issues.map(([name,dev])=>name+"："+(dev.detail || "离线")).join("　");
  if (!v.camera?.online) clearFrame();
  if (v.calibration && !s.calDirty && v.calibration.version !== s.calVersion) fillCalibration(v.calibration);
  if (s.result?.state === "current" && (!before || before.scene_version!==v.scene_version || before.camera?.online!==v.camera?.online || before.stable!==v.stable || before.calibration?.version !== v.calibration?.version || before.actuator?.online!==v.actuator?.online)) renderResult();
}
function clearFrame() {
  s.frameValid=false;
  $$(".camera-stage").forEach(x=>x.classList.remove("frame-ready"));
}
async function pollStatus() {
  if (s.polling) return; s.polling = true;
  try {handleStatus(await api("status"));}
  catch (_) {
    s.serverOnline=false;clearFrame();
    if (s.probeScene !== null) expireProbe("工作台连接中断，请恢复连接后重新识别。");
    $("#connection-notice").textContent="工作台服务连接中断。已打开的证据仍可查看，连接恢复后可继续查询。"; $("#connection-notice").hidden=false;
    $("#run-badge").textContent="服务离线"; $("#run-badge").className="badge alert"; $("#stability").textContent="连接中断"; $("#scene-dot").classList.remove("online");
    $("#frame-label").textContent="主机采样 — FPS  /  FRAME —"; $("#camera-recognize").disabled=true;
    syncSnapshotControls();
    showQtSteamFeedback(s.status?.actuator_mode === "qtsteam" ? s.status.actuator : null, false);
    ["#cam-state","#model-state","#servo-state"].forEach(id=>onlineChip(id,{online:false,detail:"无法连接工作台服务"})); if(s.result?.state==="current")renderResult();
  } finally {s.polling=false;}
}
function fitPlanes() {
  if (!s.frameSize) return;
  const [imgW,imgH]=s.frameSize;
  $$(".camera-stage").forEach(stage=>{
    const w=stage.clientWidth,h=stage.clientHeight; if (!w||!h)return;
    const factor=Math.min(w/imgW,h/imgH);
    const plane=$(".frame-plane",stage); plane.style.width=imgW*factor+"px";plane.style.height=imgH*factor+"px";
  });
}
async function pollFrame() {
  if(s.loadingFrame || !s.serverOnline || !s.status?.camera?.online || !["desk","calibration"].includes(s.page))return;
  s.loadingFrame=true; let next;
  try{
    const resp=await fetch("/api/frame.jpg",{cache:"no-store"});if(!resp.ok)throw Error();
    next=URL.createObjectURL(await resp.blob());const image=new Image();image.src=next;await image.decode();
    if (!s.serverOnline || !s.status?.camera?.online) return;
    const last=s.frameUrl;s.frameUrl=next;next=null;s.frameSize=[image.naturalWidth,image.naturalHeight];s.frameValid=true;
    $$(".live-img").forEach(img=>img.src=s.frameUrl);
    $$(".camera-stage").forEach(x=>x.classList.add("frame-ready"));fitPlanes();drawZones();
    if (last)URL.revokeObjectURL(last);
  } catch(_){clearFrame();} finally{if(next)URL.revokeObjectURL(next);s.loadingFrame=false;}
}
function shape(svg,tag,attrs) {
  const child=document.createElementNS("http://www.w3.org/2000/svg",tag);
  Object.entries(attrs).forEach(([k,v])=>child.setAttribute(k,String(v)));svg.append(child);return child;
}
function drawZones() {
  [["#desk-stage",s.status?.calibration,s.overlay],["#cal-stage",readCalibration(false),true]].forEach(([id,c,show])=>{
    const stage=$(id), svg=$(".geometry",stage);svg.replaceChildren();
    stage.querySelectorAll(".zone-label,.pivot-dot").forEach(x=>x.remove());
    if(!c || !show || !Number.isFinite(c.origin_x)||!Number.isFinite(c.origin_y))return;
    const x=c.origin_x*1000,y=c.origin_y*1000;
    const ends=[c.left_deg,c.right_deg].map(deg=>x+y*Math.tan(deg*Math.PI/180));
    if(id==="#cal-stage" && c.mask){const [x0,y0,x1,y1]=c.mask;shape(svg,"rect",{x:x0*1000,y:y0*1000,width:Math.max(0,x1-x0)*1000,height:Math.max(0,y1-y0)*1000,fill:"#e2ac4b","fill-opacity":.18,stroke:"#ffd982","stroke-dasharray":"4 4"});}
    ends.forEach(x2=>{shape(svg,"line",{x1:x,y1:y,x2,y2:0,stroke:"#102418","stroke-width":3,"stroke-opacity":.4,"stroke-dasharray":"6 6"});shape(svg,"line",{x1:x,y1:y,x2,y2:0,stroke:"#e9f2bf","stroke-width":1.25,"stroke-dasharray":"6 6"});});
    const plane=$(".frame-plane",stage),pivot=element("span","pivot-dot");pivot.style.left=c.origin_x*100+"%";pivot.style.top=c.origin_y*100+"%";plane.append(pivot);
    const slice=Math.min(.23,c.origin_y*.5);const bounds=[0,...[c.left_deg,c.right_deg].map(d=>Math.min(1,Math.max(0,c.origin_x+(c.origin_y-slice)*Math.tan(d*Math.PI/180)))),1];
    ["左区","中区","右区"].forEach((label,i)=>{if(bounds[i+1]-bounds[i]<.10)return;const n=element("span","zone-label",label);n.style.left=(bounds[i]+bounds[i+1])*50+"%";n.style.top=slice*100+"%";plane.append(n);});
  });
}
function showEvidence(frame) {
  if(!frame?.evidence_url)return;
  $("#evidence-img").src=frame.evidence_url; $("#evidence-caption").textContent=evidenceCaption(frame);
  $("#evidence-dialog").showModal();
}
function evidenceCaption(e) {
  return timeText(e.captured_at)+" · "+sourceLabel(e.source)+" · 帧 "+(e.frame_id ?? "—")+" · 场景 "+(e.scene_version ?? "—")+" · 标定 "+(e.calibration_version ?? "—");
}
function imageButton(frame,css) {
  const b=button("",css,()=>showEvidence(frame)), img=element("img");img.src=frame.evidence_url;img.loading="lazy";img.alt="打开 "+timeText(frame.captured_at)+" 的证据原图";b.append(img);return b;
}
function paintRecords(list,rows) {
  list.replaceChildren();
  if(!rows.length){list.append(element("div","empty-list","等待第一条有效观察。画面稳定并完成识别后，证据会出现在这里。"));return;}
  rows.forEach(row=>{
    const div=element("div","record"), middle=element("div","record-text"), right=element("div","record-time",timeText(row.captured_at,true));
    const seen=(row.observations || []).filter(x=>x.status==="visible"), ambiguous=(row.observations || []).filter(x=>x.status==="uncertain");
    const summary=seen.map(x=>itemName(x.item_id)+" · "+(zones[x.zone] || "区域未定")).join("，");
    middle.append(element("strong","",summary || (ambiguous.length ? "匹配不确定" : "未确认可见物品")));
    const details=[sourceLabel(row.source),"场景 "+row.scene_version];if(ambiguous.length)details.push("待确认 "+ambiguous.map(x=>itemName(x.item_id)).join("、"));
    middle.append(element("p","",details.join(" / ")));
    right.append(element("small","",timeText(row.captured_at).split(" ")[0]+(Number.isFinite(row.latency_ms)?" · "+(row.latency_ms/1000).toFixed(2)+" s":"")));
    div.append(row.evidence_url?imageButton(row,"record-preview"):element("div"),middle,right);list.append(div);
  });
}
function renderItems() {
  const g=$("#item-grid"),chips=$("#shortcuts"),demo=$("#demo-items");
  const saved=new Map($$("select",demo).map(x=>[x.name,x.value]));g.replaceChildren();chips.replaceChildren();demo.replaceChildren();
  $("#item-count").textContent="已登记 "+s.items.length+" / 5 件物品";
  $("#register-open").disabled=s.items.length>=5;$("#register-open").title=s.items.length>=5?"五件物品档案已满":"";
  if(!s.items.length)g.append(element("div","panel empty-list","先登记一件想找的物品，并添加参考照片。"));
  s.items.forEach((item,i)=>{
    const card=element("article","panel item-card"),pic=element("div","item-picture"),info=element("div","item-details");
    if(item.photos?.[0]){const img=element("img");img.src=item.photos[0];img.alt=item.name+"参考照片";img.loading="lazy";pic.append(img);}else{pic.append(icon("items"));}
    info.append(element("h2","",item.name),element("p","",item.description || "尚无外观描述"),element("p","","别名："+((item.aliases || []).join("、") || "无")),element("p","","参考照片 "+(item.photos?.length || 0)+" 张"));
    function selectItem(){location.hash="desk";$("#question").value="我的"+item.name+"在哪里？";ask(false,item.id);}
    info.append(button("查找物品","secondary",selectItem,"search"));card.append(pic,info);g.append(card);
    if(i<3)chips.append(button(item.name,"shortcut",selectItem));
    const label=element("label","",item.name),sel=element("select");sel.name=item.id;
    [["","保持当前"],["left","左区"],["center","中区"],["right","右区"],["hidden","移出 / 遮挡"],["duplicate","放置两个相同物品"]].forEach(([value,text])=>sel.add(new Option(text,value)));
    sel.value=saved.get(item.id) || "";label.append(sel);demo.append(label);
  });
}
async function refreshData() {
  if(s.refreshing)return;s.refreshing=true;
  try{
    const [items,history]=await Promise.all([api("items"),api("timeline")]);
    const itemVersion=JSON.stringify(items),histVersion=JSON.stringify(history);
    const changedItems=itemVersion!==s.itemVersion;
    if(changedItems){s.items=items;s.itemVersion=itemVersion;renderItems();}
    if(histVersion!==s.historyVersion || changedItems){s.history=history;s.historyVersion=histVersion;paintRecords($("#recent-list"),history.slice(0,3));paintRecords($("#history-list"),history);}
  }finally{s.refreshing=false;}
}
async function ask(recheck = false, itemId) {
  if(s.querying || s.moving)return;
  const text=(recheck?s.question?.text:$("#question").value)?.trim();if(!text){$("#question").focus();return;}
  const body={text};if(itemId)body.item_id=itemId;else if(recheck && s.question?.item_id)body.item_id=s.question.item_id;
  s.question=body;s.found=false;s.querying=true;s.result=null;renderResult();
  try{s.result=await jsonCall(recheck?"recheck":"query",body);}
  catch(e){s.result={state:"error",message:e.message};}
  finally{s.querying=false;renderResult();pollStatus();refreshData().catch(()=>{});}
}
async function confirmForward(result) {
  if(s.moving || !result.action?.confirmation_id)return;
  s.moving=true;renderResult();
  try {
    result.action={...await jsonCall("move/confirm",{confirmation_id:result.action.confirmation_id}),completed:true};
  } catch(e) {
    result.action={ok:false,kind:"forward",detail:e.message,completed:true};
  } finally {
    s.moving=false;renderResult();pollStatus();
  }
}
function renderResult() {
  const box=$("#result-body"),badge=$("#result-state"),askBtn=$("#ask-button");box.replaceChildren();askBtn.disabled=s.querying || s.moving;
  $$(".shortcut").forEach(n=>n.disabled=s.querying || s.moving);
  if(s.querying){badge.textContent="复核中";badge.className="badge neutral";box.append(element("p","muted","正在检索记录并复核当前桌面…"));return;}
  const r=s.result;if(!r)return;
  const e=r.evidence,v=s.status;
  const expired=r.state==="current" && (!s.serverOnline || !v?.camera?.online || !v.stable || (e && (v.scene_version!==e.scene_version || (v.calibration?.version!=null && v.calibration.version!==e.calibration_version))));
  const state=expired?"history":r.state;
  const states={current:["当前确认可见","valid"],history:["最后确认位置","past"],uncertain:["匹配不确定","alert"],none:["暂无记录","neutral"],error:["查询失败","alert"]};
  const [title,cls]=states[state] || states.error;badge.textContent=s.found?"已找到":title;badge.className="badge "+(s.found?"valid":cls);
  box.append(element("p","",s.found?"已结束本次查找。":expired?"当前场景已失效。下方保留上次确认的画面和时间。":r.message));
  if(r.zone && zones[r.zone])box.append(element("p","result-zone",(state==="history"?"上次位置 · ":"确认位置 · ")+zones[r.zone]));
  if(e?.evidence_url){
    box.append(imageButton(e,"result-evidence"),element("p","evidence-meta",evidenceCaption(e)));
    const seen = e.observations?.find(o => o.item_id === r.item?.id);
    if (seen?.reason && seen.reason !== r.message) box.append(element("p","evidence-meta","识别依据 · " + seen.reason));
  }
  if(r.action && (!expired || r.action.completed)){
    const label=r.action.kind==="forward" ? "小车动作 · " : state==="history" ? "上次位置指向 · " : "指针反馈 · ";
    const note=element("p","pointer-note"+(r.action.ok || r.action.requires_confirmation?"":" failed"),label+(r.action.detail || (r.action.ok?"已收到 ACK":"执行失败")));box.append(note);
  }
  if(s.found)return;
  const actions=element("div","result-actions");
  if(r.action?.requires_confirmation && state==="current"){
    const forward=button(s.moving?"执行中…":"确认前进一次","primary",()=>confirmForward(r),"arrow");
    forward.disabled=s.moving || !v?.actuator?.online;actions.append(forward);
  }
  (r.candidates || []).forEach(p=>{if(p?.id)actions.append(button(p.name || p.id,"secondary",()=>ask(false,p.id)));});
  if(state!=="error" && s.question){actions.append(button("重新观察","secondary",()=>ask(true),"refresh"));}
  if(["current","history"].includes(state)){actions.append(button("找到了","secondary",async evt=>{
    if (s.moving) return;
    evt.currentTarget.disabled=true;
    try {await jsonCall("found",{});s.found=true;renderResult();}catch(e){toast(e.message);renderResult();}
  },"check"));}
  if(actions.childElementCount)box.append(actions);
}
function initCalibration() {
  [["left","左区"],["center","中区"],["right","右区"],["idle","待机"]].forEach(([key,label])=>{
    const wrap=element("label","",label+" °"),input=element("input");Object.assign(input,{type:"number",name:"angle_"+key,min:0,max:180,step:1,required:true});wrap.append(input);$("#angle-fields").append(wrap);
    $("#test-directions").append(button(label,"secondary",async e=>{
      if(s.calDirty){toast("请先保存标定，再试指已保存的角度。");return;}
      const buttons=$$("#test-directions button");buttons.forEach(n=>n.disabled=true);
      try{const r=await jsonCall("calibration/test",{zone:key});toast(r.detail || r.message || (r.ok?"已收到指令回执":"指针未确认"));}
      catch(err){toast(err.message);}finally{buttons.forEach(n=>n.disabled=false);}
    },"pointer"));
  });
  ["左边 X","上边 Y","右边 X","下边 Y"].forEach((key,i)=>{
    const wrap=element("label","",key),input=element("input");
    Object.assign(input,{type:"number",name:"mask_"+i,min:0,max:1,step:"any"});wrap.append(input);$("#mask-fields").append(wrap);
  });
}
function toggleMask() {
  const enabled=$("#cal-form").elements.use_mask.checked;$("#mask-fields").hidden=!enabled;
  $$("#mask-fields input").forEach(n=>{n.required=enabled;n.disabled=!enabled;});
}
function fillCalibration(c) {
  const f=$("#cal-form").elements;
  ["origin_x","origin_y","left_deg","right_deg"].forEach(k=>f[k].value=c[k] ?? "");
  ["left","center","right","idle"].forEach(k=>f["angle_"+k].value=c.angles?.[k] ?? "");
  f.use_mask.checked=Array.isArray(c.mask);
  (c.mask || [.44,.86,.56,1]).forEach((n,i)=>f["mask_"+i].value=n);
  s.calVersion=c.version ?? null;s.calDirty=false;$("#cal-version").textContent="标定 "+(s.calVersion ?? "—");
  toggleMask();drawZones();
}
async function loadCalibration() {const c=await api("calibration");if(!s.calDirty)fillCalibration(c);}
function readCalibration(strict=true) {
  const form=$("#cal-form"),f=form.elements;
  if(!f.origin_x.value || !f.origin_y.value || !f.left_deg.value || !f.right_deg.value)return null;
  const num=k=>f[k].valueAsNumber;
  const c={origin_x:num("origin_x"),origin_y:num("origin_y"),left_deg:num("left_deg"),right_deg:num("right_deg"),angles:{},mask:null};
  ["left","center","right","idle"].forEach(k=>c.angles[k]=num("angle_"+k));
  if(f.use_mask.checked)c.mask=[0,1,2,3].map(k=>num("mask_"+k));
  if(strict && c.left_deg>=c.right_deg)throw Error("左边界角度应小于右边界。");
  if(strict && c.mask && !(c.mask[0]<c.mask[2] && c.mask[1]<c.mask[3]))throw Error("排除区域须满足左边小于右边、上边小于下边。");
  return c;
}
function updatePhotos() {
  const previews=$("#photo-previews");previews.replaceChildren();
  s.photos.forEach((p,i)=>{
    const box=element("div","photo-preview"),img=element("img");img.src=p.url;img.alt="参考照片 "+(i+1);
    const rm=button("×","",()=>{URL.revokeObjectURL(p.url);s.photos.splice(i,1);updatePhotos();});rm.setAttribute("aria-label","移除第 "+(i+1)+" 张照片");box.append(img,rm);previews.append(box);
  });
  $("#photo-count").textContent=s.photos.length+" / 5";
  $("#photo-input").disabled=s.photos.length>=5;$("#capture-photo").disabled=s.photos.length>=5;
}
function addPhoto(file) {
  if(s.photos.length>=5)throw Error("最多可添加 5 张照片。");
  if(file.size>6*1024*1024)throw Error("请选择 6 MB 以内的单张照片。");
  if(!["image/jpeg","image/png","image/webp"].includes(file.type))throw Error("请选择 JPEG、PNG 或 WebP 图片。");
  s.photos.push({file,url:URL.createObjectURL(file)});updatePhotos();
}
function closeCrop() {
  if(s.crop)URL.revokeObjectURL(s.crop.url);
  s.crop=null;$("#crop-box").hidden=true;
}
function resetRegistration() {
  closeCrop();s.photos.forEach(p=>URL.revokeObjectURL(p.url));s.photos=[];$("#register-form").reset();$("#register-error").textContent="";updatePhotos();
}
async function startCrop() {
  const err=$("#register-error");err.textContent="";
  if(!s.status?.camera?.online){err.textContent="摄像头离线，可从本地选择参考照片。";return;}
  let url;
  try{
    const r=await fetch("/api/frame.jpg",{cache:"no-store"});if(!r.ok)throw Error("当前帧暂不可用，请重试。");
    url=URL.createObjectURL(await r.blob());const img=new Image();img.src=url;await img.decode();
    closeCrop();s.crop={url,img,rect:null,anchor:null};url=null;
    const canvas=$("#crop-canvas");const scale=Math.min(1,800/img.naturalWidth);
    canvas.width=Math.max(1,Math.round(img.naturalWidth*scale));canvas.height=Math.max(1,Math.round(img.naturalHeight*scale));
    $("#crop-box").hidden=false;drawCrop();
  }catch(e){err.textContent=e.message;}finally{if(url)URL.revokeObjectURL(url);}
}
function drawCrop() {
  if(!s.crop)return;const canvas=$("#crop-canvas"),ctx=canvas.getContext("2d");
  ctx.clearRect(0,0,canvas.width,canvas.height);ctx.drawImage(s.crop.img,0,0,canvas.width,canvas.height);
  if(s.crop.rect){const [x,y,w,h]=s.crop.rect;ctx.strokeStyle="#dcf476";ctx.lineWidth=3;ctx.strokeRect(x,y,w,h);}
}
function cropPoint(ev) {
  const c=$("#crop-canvas"),r=c.getBoundingClientRect();
  return [Math.min(c.width,Math.max(0,(ev.clientX-r.left)*c.width/r.width)),Math.min(c.height,Math.max(0,(ev.clientY-r.top)*c.height/r.height))];
}
async function addCrop() {
  const p=s.crop;if(!p)return;
  if(!p.rect || p.rect[2]<8 || p.rect[3]<8){$("#register-error").textContent="请先在画面中拖选物品范围。";return;}
  const src=$("#crop-canvas"),[x,y,w,h]=p.rect,scale=p.img.naturalWidth/src.width;
  const c=element("canvas");c.width=Math.max(1,Math.round(w*scale));c.height=Math.max(1,Math.round(h*scale));
  c.getContext("2d").drawImage(p.img,x*scale,y*scale,w*scale,h*scale,0,0,c.width,c.height);
  const blob=await new Promise(resolve=>c.toBlob(resolve,"image/jpeg",.9));if(!blob)throw Error("无法生成参考照片。");
  addPhoto(new File([blob],"reference-"+Date.now()+".jpg",{type:"image/jpeg"}));$("#register-error").textContent="";closeCrop();
}
function attachEvents() {
  window.addEventListener("hashchange",goPage);window.addEventListener("resize",fitPlanes);
  setupDictation();
  $("#ask-form").addEventListener("submit",e=>{e.preventDefault();ask();});
  $("#question").addEventListener("keydown",e=>{if(e.key==="Enter" && !e.shiftKey && !e.isComposing && e.keyCode!==229){e.preventDefault();ask();}});
  $("#overlay-toggle").addEventListener("click",e=>{s.overlay=!s.overlay;e.currentTarget.setAttribute("aria-pressed",String(s.overlay));drawZones();});
  $("#history-refresh").addEventListener("click",()=>refreshData().catch(e=>toast(e.message)));
  $("#demo-form").addEventListener("submit",async e=>{
    e.preventDefault();const values=Object.fromEntries([...new FormData(e.target)].filter(([,v])=>v));
    if(!Object.keys(values).length){toast("请选择至少一件物品的新位置。");return;}
    const submit=e.submitter;submit.disabled=true;
    try{await jsonCall("demo/scene",{positions:values});$$("select",e.target).forEach(n=>n.value="");toast("已更新模拟桌面，等待自动观察。");await pollStatus();}
    catch(err){toast(err.message);}finally{submit.disabled=false;}
  });
  $("#cal-form").addEventListener("input",()=>{s.calDirty=true;toggleMask();drawZones();$("#cal-version").textContent="标定未保存";});
  $("#cal-form").addEventListener("submit",async e=>{
    e.preventDefault();const btn=e.submitter;btn.disabled=true;
    try{const c=readCalibration();if(!c)throw Error("请填写完整的轴心与边界。");if(s.calVersion!=null)c.version=s.calVersion;fillCalibration(await jsonCall("calibration",c,"PUT"));await pollStatus();toast("标定已保存。");}catch(err){toast(err.message);}finally{btn.disabled=false;}
  });
  $("#cal-stage .frame-plane").addEventListener("click",e=>{
    if(!s.frameValid)return;const form=$("#cal-form"),r=e.currentTarget.getBoundingClientRect();
    form.elements.origin_x.value=((e.clientX-r.left)/r.width).toFixed(3);form.elements.origin_y.value=((e.clientY-r.top)/r.height).toFixed(3);
    form.dispatchEvent(new Event("input"));
  });
  $$("[data-close]").forEach(b=>b.addEventListener("click",()=>$("#"+b.dataset.close).close()));
  $("#register-open").addEventListener("click",()=>{resetRegistration();$("#register-dialog").showModal();});
  $("#register-dialog").addEventListener("close",resetRegistration);
  $("#photo-input").addEventListener("change",e=>{
    const err=$("#register-error");err.textContent="";
    try{for(const f of e.target.files)addPhoto(f);}catch(ex){err.textContent=ex.message;}
    e.target.value="";
  });
  $("#capture-photo").addEventListener("click",startCrop);$("#crop-cancel").addEventListener("click",closeCrop);
  const canvas=$("#crop-canvas");
  canvas.addEventListener("pointerdown",e=>{if(!s.crop)return;canvas.setPointerCapture(e.pointerId);s.crop.anchor=cropPoint(e);s.crop.rect=null;drawCrop();});
  canvas.addEventListener("pointermove",e=>{if(!s.crop?.anchor)return;const [x,y]=cropPoint(e),[a,b]=s.crop.anchor;s.crop.rect=[Math.min(x,a),Math.min(y,b),Math.abs(x-a),Math.abs(y-b)];drawCrop();});
  const endCrop=()=>{if(s.crop)s.crop.anchor=null;};canvas.addEventListener("pointerup",endCrop);canvas.addEventListener("pointercancel",endCrop);
  $("#crop-add").addEventListener("click",()=>addCrop().catch(e=>$("#register-error").textContent=e.message));
  $("#register-form").addEventListener("submit",async e=>{
    e.preventDefault();const err=$("#register-error"),form=e.target,btn=e.submitter;err.textContent="";
    if(!s.photos.length){err.textContent="请至少添加一张参考照片。";return;}
    const data=new FormData(form);s.photos.forEach(p=>data.append("photos",p.file,p.file.name));btn.disabled=true;
    try{await api("items",{method:"POST",body:data});$("#register-dialog").close();await refreshData();toast("物品已登记，正在等待新的观察。");}
    catch(ex){err.textContent=ex.message;}finally{btn.disabled=false;}
  });
}
function setupDictation() {
  const Recognition = window.SpeechRecognition || window.webkitSpeechRecognition;
  if (!Recognition) return;
  const control = $("#dictate");
  const speech = new Recognition();
  speech.lang = "zh-CN";
  speech.continuous = false;
  speech.interimResults = false;
  let listening = false;
  control.hidden = false;
  control.addEventListener("click", () => {
    try {
      if (listening) speech.stop();
      else speech.start();
    } catch (_) {
      toast("语音输入暂不可用，可直接输入问题。");
    }
  });
  speech.onstart = () => {
    listening = true;
    control.textContent = "正在听 · 停止";
    control.setAttribute("aria-pressed","true");
  };
  speech.onresult = event => {
    const text = event.results[0]?.[0]?.transcript;
    if (text) { $("#question").value = text; $("#question").focus(); }
  };
  speech.onerror = () => toast("未收到语音，请检查麦克风或输入文字。");
  speech.onend = () => {
    listening = false;
    control.textContent = "语音输入";
    control.setAttribute("aria-pressed","false");
  };
}
$("#camera-recognize").addEventListener("click", async e => {
  const button = e.currentTarget, output = $("#camera-recognition-result");
  if (!s.serverOnline || !s.status?.camera?.online || !s.status?.stable || s.status?.busy || s.probeBusy || s.snapshotBusy) return;
  const scene = s.status.scene_version;
  s.probeBusy = true; s.probeScene = scene; s.probeExpires = Date.now() + 45000;
  syncProbeButton(); button.setAttribute("aria-busy", "true");
  output.textContent = "正在识别当前帧…";
  try {
    const result = await api("camera/recognize", {method:"POST"});
    if (!s.serverOnline || !s.status?.camera?.online || !s.status?.stable || s.status.scene_version !== scene || result.scene_version !== scene) {
      expireProbe();
      return;
    }
    const items = result.objects.map(item => `${item.name}（${item.position}）`).join("、");
    output.textContent = `${items || "未识别到清晰物体"} · 帧 ${result.frame_id} · ${result.latency_ms} ms`;
    s.probeScene = scene;
    s.probeExpires = Date.parse(result.captured_at) + (s.status?.vision_strategy?.observation_max_age_s ?? 20) * 1000;
  } catch (error) {
    expireProbe(error.message);
  } finally {
    s.probeBusy = false;
    button.removeAttribute("aria-busy");
    syncProbeButton();
  }
});
$("#camera-analyze-snapshot").addEventListener("click", async e => {
  if (!s.serverOnline || !s.status?.snapshot?.available || s.status?.busy || s.probeBusy || s.snapshotBusy) return;
  const button = e.currentTarget, output = $("#snapshot-analysis-result"), image = $("#snapshot-analysis-img");
  image.hidden = true;
  image.removeAttribute("src");
  output.textContent = "正在分析最近一张图片…";
  s.snapshotBusy = true;
  button.setAttribute("aria-busy", "true");
  syncProbeButton();
  try {
    const result = await api("camera/analyze-snapshot", {method:"POST"});
    if (result.kind !== "snapshot" || !Array.isArray(result.objects) || !Number.isFinite(Date.parse(result.captured_at)) || typeof result.image_url !== "string" || !result.image_url.startsWith("data:image/jpeg;base64,")) {
      throw new Error("单张分析结果不完整，请重新分析图片。");
    }
    const items = result.objects.map(item => `${item.name}（${item.position}）`).join("、");
    output.textContent = `图片拍摄于 ${timeText(result.captured_at)} · 帧 ${result.frame_id} · ${result.latency_ms} ms\n${items || "这张图片中未识别到清晰物体"}`;
    image.src = result.image_url;
    image.alt = `${timeText(result.captured_at)} 拍摄、帧 ${result.frame_id} 的冻结图片；仅供本次图片分析`;
    image.hidden = false;
  } catch (error) {
    output.textContent = error.message;
  } finally {
    s.snapshotBusy = false;
    button.removeAttribute("aria-busy");
    syncProbeButton();
  }
});
initCalibration();attachEvents();goPage();
const tick=()=>$("#clock").textContent=timeText(new Date(),true);tick();setInterval(tick,1000);
async function initial() {await pollStatus();await Promise.allSettled([pollFrame(),refreshData()]);}
initial();
setInterval(()=>{if(!document.hidden)pollStatus();},1200);
setInterval(()=>{if(!document.hidden)pollFrame();},1000);
setInterval(()=>{if(!document.hidden && s.serverOnline)refreshData().catch(()=>{});},3000);
document.addEventListener("visibilitychange",()=>{if(!document.hidden)initial();});
