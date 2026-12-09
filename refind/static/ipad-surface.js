window.initSurfaceSurvey = function (api) {
  const el = key => document.getElementById("surface-" + key);
  const base = "/api/table-survey/";
  let state = {}, busy = false, pendingPoll = false, version = 0, owner = "", launched = "", fieldTable = "";

  const fixed = (n, digits=1) => Number.isFinite(n) ? n.toFixed(digits) : "—";
  const phases = {calibration:"正在测速", calibrated:"测速完成", edge:"沿边行驶", turn:"角上调整",
    recorded:"四边记录已保存", mapped:"矩形地图已保存", waiting_camera:"等待新画面或识别", turning:"正在转向", driving:"沿路线前进",
    detour:"绕障行驶", rejoining:"返回原路线", localizing:"停车定位", shadow:"检查障碍背面", observing:"到点识别", coverage:"开始巡检", found:"已找到目标", partial:"本轮有未确认路段",
    finishing:"等待最后的识别回执", complete:"已完成计划观察", stopped:"已停车", error:"任务中止"};
  const recoveryText = {range:"已停车，等待新的有效测距。", near:"已停车，请让前方距离大于 15 cm。",
    ready:"测距已恢复，可以点「前进」继续当前边。"};
  const forwardBlocked = () => ["range","near"].includes(state.job?.forward_recovery);
  function draw(rect, plan, job) {
    const fig = el("figure");
    fig.hidden = !rect;
    if (!rect) return;
    const c = el("map"), g = c.getContext("2d");
    const scale = Math.min(752 / rect.length_cm,372 / rect.width_cm);
    const px = x => 24+x*scale, py = y => 24+(rect.width_cm-y)*scale;
    const point = (x,y,r,color) => {g.fillStyle=color;g.beginPath();g.arc(px(x),py(y),r,0,2*Math.PI);g.fill();};
    const line = (points, color, dashed) => {
      if (!points.length) return;
      g.beginPath();g.strokeStyle=color;g.lineWidth=2;g.setLineDash(dashed ? [6,5] : []);
      points.forEach(([x,y],i) => i ? g.lineTo(px(x),py(y)) : g.moveTo(px(x),py(y)));g.stroke();g.setLineDash([]);
    };
    g.clearRect(0,0,c.width,c.height);g.strokeStyle="#465342";g.lineWidth=2;
    g.strokeRect(px(0),24,scale*rect.length_cm,scale*rect.width_cm);
    const pad = rect.inset_cm, points = plan?.points || [];
    const guard=plan?.drive_inset_cm;
    if (guard && rect.length_cm>2*guard && rect.width_cm>2*guard) {
      const x=rect.length_cm-guard,y=rect.width_cm-guard;
      line([[guard,guard],[x,guard],[x,y],[guard,y],[guard,guard]],"#a04a19",true);
    }
    if (plan?.vertices) line(plan.vertices,"#587b3d",false);
    const covered=new Set(job?.covered), missed=new Set(job?.missed);
    points.forEach((p,i)=>point(p.x,p.y,3,covered.has(i)?"#287642":missed.has(i)?"#ad572e":"#63755c"));
    for(const [x,y,r] of job?.obstacles||[]) point(x,y,r*scale,"rgba(166,70,43,.28)");
    line(job?.track||[],"#346ca6",false);
    const [sx,sy]=plan?.vertices?.[0] || [pad,pad]; point(sx,sy,4,"#213825");
    if(plan){g.fillStyle="#213825";g.font="14px sans-serif";g.fillText("起点 →",px(sx)+5,py(sy)-5);}
    if(job?.pose) point(job.pose[0],job.pose[1],5,"#1951a3");
  }
  function render() {
    const job=state.job||{}, saved=state.saved||{}, active=!!job.active, table=state.table_id;
    const fit = saved.fit, rect = saved.rectangle;
    const teaching = active && job.mode === "boundary" && job.corner_taps;
    if (fieldTable !== table) {
      fieldTable = table;
      el("confirm").checked = false;
      el("position").textContent="";
      el("use-markers").checked=false;
    }
    el("table").textContent=state.name ? state.name+" · 切换桌面" : "选择或新建桌面";
    el("phase").textContent=phases[job.phase] || (rect ? (state.plan_issue ? "已保存矩形地图" : "可以寻物") : saved.corner_trace && !fit ? "等待本桌测速" : "可以记录起点");
    if (job.forward_recovery) el("phase").textContent=forwardBlocked() ? "前进已暂停" : "可以继续示教";
    const counts=job.mode==="coverage" ? "已送 AI "+(job.sent||0)+" 帧 · 已完成 "+(job.covered||[]).length+"/"+job.total+" 段 · 未确认 "+(job.missed||[]).length+" 段" : "";
    const measurement=job.measurement ? "本次实际驱动 "+fixed(job.measurement.drive_ms/1000,3)+" s · "+job.measurement.samples.length+" 个测距样本" : "";
    const behind=job.shadows?.length ? "已观察障碍背面 "+job.shadows.filter(s=>s.observed).length+"/"+job.shadows.length : "";
    el("detail").textContent=[recoveryText[job.forward_recovery],job.detail,measurement,counts,behind,job.last_model_error,job.stop_error].filter(Boolean).join(" · ");
    const band=fit?.steady_ms;
    el("speed").textContent=fit ? (band ? "匀速 "+fixed(fit.speed_cm_s,2)+" cm/s，采用 "+fixed(band[0]/1000,2)+"–"+fixed(band[1]/1000,2)+" s。" : "旧标定速度 "+fixed(fit.speed_cm_s,2)+" cm/s，重新测速可查看匀速段。")+"全程位移 "+fixed(fit.distance_cm)+" cm。" : "当前桌面尚无测速数据。";
    const samples=job.measurement?.samples || fit?.samples || [];
    el("samples").hidden=!samples.length;
    const rows=samples.map(([ms,mm],i)=>{ const row=document.createElement("tr"),prev=samples[i-1];
      const currentFit = !job.measurement || job.phase==="calibrated";
      const used = prev && currentFit && band ? (prev[0]>=band[0] && ms<=band[1] ? "匀速段" : "已排除") : "—";
      for(const value of [fixed(ms/1000,3), mm ? fixed(mm/10) : "无回波",prev && mm && prev[1] && ms>prev[0] ? fixed((prev[1]-mm)*100/(ms-prev[0]),2):"—",used]){ row.insertCell().textContent=value; }return row;});
    el("samples").querySelector("tbody").replaceChildren(...rows);
    const edges = teaching ? job.edges : rect?.edges || saved.corner_trace?.edges || saved.corner_draft?.edges || [];
    el("records").hidden = !edges.length;
    el("edges").replaceChildren(...edges.map((edge,index) => {
      const item = document.createElement("li");
      const place = index === 3 ? "返回起点" : "桌角 " + (index+2);
      const distance = Number.isFinite(edge.cm) ? " · "+fixed(edge.cm)+" cm" : "";
      item.textContent = place+" · 到角 "+fixed(edge.since_start_s)+" s · 行驶 "+fixed(edge.drive_ms/1000,2)+" s"+distance;
      return item;
    }));
    const idle = !!table && !active && !busy;
    const mine = teaching && owner === job.id && !busy;
    el("mark").disabled = teaching ? !mine || !job.edge_ms : !idle;
    el("mark").textContent = teaching ? (edges.length === 3 ? "回到起点，保存地图" : "记录桌角 "+(edges.length+2))
      : (rect || saved.corner_trace || saved.corner_draft ? "重新记录起点" : "记录起点");
    el("drive").hidden = !teaching;
    for (const key of ["left","right"]) el(key).disabled = !mine;
    el("forward").disabled = !mine || forwardBlocked();
    const draft = saved.corner_draft;
    el("edge-info").textContent = teaching ? "已记录 "+(edges.length+1)+" / 4 个桌角" :
      saved.corner_trace ? "已有一圈完整的四边记录" : draft ? "上次已记录 "+(draft.edges.length+1)+" / 4 个桌角" : "";
    const areaLabel = rect?.bounds_source === "wheel_path" ? "圈定范围约 " : "桌面约 ";
    el("size").textContent = teaching ? "" : saved.map_issue || (rect ? areaLabel+fixed(rect.length_cm)+" × "+fixed(rect.width_cm)+" cm" :
      saved.corner_trace ? "到角时间已保存，完成测速后自动计算长宽。" : "");
    if(!teaching && rect && (rect.opposite_error>.15 || rect.turn_spread>.30))
      el("size").textContent+=" 对边长度或转向用时差异较大，请核对尺寸和转向。";
    el("found").hidden=!job.found_image;
    if(job.found_image) el("found").href=job.found_image;
    el("cal").disabled = !idle;
    el("plan").disabled = !idle || !rect;
    el("floor").disabled=!idle;
    el("locate").disabled=!idle || !rect || !saved.floor_camera;
    el("use-markers").disabled=!idle || !saved.floor_camera;
    el("run").disabled = !idle || !rect || !!state.plan_issue || !el("confirm").checked || !(el("target").value.trim() || el("photo").files.length);
    el("route-note").textContent = rect ? (saved.footprint ? "按本桌已保存的视野设置规划路线。" :
      "按预设视野估算扫描范围，开始寻物时自动规划路线。") : saved.corner_trace && !fit ?
      "四边时间已保存。完成第一步测速后，工作台会换算长宽并规划蛇形路线。" : "记录四边并完成测速后，即可按地图寻物。";
    if(rect){
      const inset=state.plan?.drive_inset_cm ?? (rect.inset_cm+Math.max(7.65,saved.footprint?.clearance ?? 10)+2.5);
      el("route-note").textContent="从图中左下起点沿第一条边出发，逐行折返向上。车轴起点距两条相邻示教线各 "+fixed(inset-rect.inset_cm)+" cm。"+(state.plan ? "本桌共 "+state.plan.rows+" 行。" : "可先预览路线。");
    }
    if (state.plan_issue) el("route-note").textContent=state.plan_issue;
    if (teaching && fit && (edges.length || job.edge_cm > 0)) {
      const trace=[[0,0]], lengths=edges.map(e=>e.cm), sign=job.turn==="left"?-1:1;
      lengths.push(job.edge_cm);
      lengths.forEach((cm,i)=>{const [x,y]=trace.at(-1), [dx,dy]=[[1,0],[0,sign],[-1,0],[0,-sign]][i];
        trace.push([x+dx*cm,y+dy*cm]);});
      const xs=trace.map(p=>p[0]), ys=trace.map(p=>p[1]), x0=Math.min(...xs),y0=Math.min(...ys);
      draw({length_cm:Math.max(1,Math.max(...xs)-x0),width_cm:Math.max(1,Math.max(...ys)-y0),inset_cm:0},null,
           {track:trace.map(([x,y])=>[x-x0,y-y0])});
      el("caption").textContent="当前圈定轨迹";
    } else {
      draw(teaching ? null : rect,state.plan,job.mode==="coverage"?job:null);
      el("caption").textContent=state.plan ? "绿色为默认蛇形路线，蓝色为"+(job.position_source==="markers"?"标记校正":"按时长估算")+"的轨迹。" : "已保存的矩形地图";
    }
  }
  async function poll() {
    if (pendingPoll || busy) return;
    pendingPoll=true; const token=version;
    try {const next=await api(base+"status?session="+encodeURIComponent(owner));if(token===version){state=next;render();}}
    catch(e){el("error").textContent=e.message;}finally{pendingPoll=false;}
  }
  async function action(path,body,start=false) {
    if(busy)return;
    busy=true;version++;el("error").textContent="";render();
    try {state=await api(base+path,body);if(start && state.job?.active){owner=state.job.id;launched=state.job.mode;}}
    catch(e){el("error").textContent=e.message;}
    finally {busy=false;render();poll();}
  }
  function handle(key, callback){el(key).onclick=()=>{try{callback();}catch(e){el("error").textContent=e.message;}};}
  handle("cal",()=>action("calibrate",{table_id:state.table_id},true));
  function step(direction) {
    return action("edge",{session:owner,sequence:state.job.sequence || 0,action:direction});
  }
  handle("mark",()=>{
    if (state.job?.active) return step("corner");
    el("confirm").checked=false;
    return action("boundary",{table_id:state.table_id},true);
  });
  for (const key of ["forward","left","right"]) handle(key,()=>step(key));
  handle("plan",()=>action("plan",{table_id:state.table_id}));
  handle("floor",async()=>{await action("floor-camera",{table_id:state.table_id});if(!el("error").textContent)el("position").textContent="已完成本桌相机标定。";});
  handle("locate",async()=>{const id=state.table_id;try {const p=await api(base+"position",{table_id:id});if(state.table_id===id)el("position").textContent="车轴 ("+fixed(p.x)+", "+fixed(p.y)+") cm，朝向 "+fixed(p.heading,0)+"°，标记 "+p.markers.join("、");} catch(e){if(state.table_id===id)el("position").textContent=e.message;}});
  handle("run",()=>{
    const f = new FormData();
    f.set("table_id",state.table_id);
    if (state.plan) f.set("plan_id",state.plan.id);
    f.set("text",el("target").value);
    f.set("confirmed",String(el("confirm").checked));
    f.set("use_markers",String(el("use-markers").checked && !el("use-markers").disabled));
    if (el("photo").files[0]) f.set("photo",el("photo").files[0]);
    el("confirm").checked=false;
    return action("start",f,true);
  });
  el("stop").onclick=async()=>{try{await api("/api/teach/stop",{});await poll();}catch(e){el("error").textContent=e.message;}};
  for(const key of ["target","photo","confirm"])el(key).addEventListener("input",render);
  document.addEventListener("visibilitychange",()=>{if(document.hidden && owner===state.job?.id && state.job?.active && launched)el("stop").click();});
  render();poll();setInterval(poll,1000);
  return {
    ownsActive: () => busy || !!(state.job?.active && owner === state.job.id && launched),
    teaching: () => !!(state.job?.active && state.job.corner_taps),
    canDrive: direction => !busy && owner === state.job?.id && ["forward","left","right"].includes(direction)
      && (direction !== "forward" || !forwardBlocked()),
    drive: step
  };
};
