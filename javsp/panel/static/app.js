import {esc, icon, same, MOVE, LINK, DIR, MODEL, MODE, ROOT, OUTPUT, PROXY, SIZE, common, groupIcons, human, methodLabel,
  diffRows, vars, field, parseInput, templated} from "./fields.js";

const $ = s => document.querySelector(s);
const app = $("#app"), dialog = $("#dialog"), savebar = $("#savebar"), notice = $("#notice");
let data, status, draft, reset = new Set(), invalid = new Map(), page, section, filter = "";
let previewTimer, previewNumber = 0, toastTimer, lastActivity = 0, busy = false;
let historyItems = [], loading = false, online = true;
const names = {setup:"等待首次配置",ready:"可以开始整理",preparing:"正在准备资源",scanning:"正在扫描",
  running:"正在整理",idle:"正在监听",done:"本批已结束",paused:"已暂停",pausing:"正在暂停",restarting:"等待重启",
  error:"运行异常",blocked:"需要人工恢复"};
const button = (label,cmd,style="primary",glyph="") =>
  `<button type="button" class="${style}" data-cmd="${cmd}">${glyph?icon(glyph):""}${esc(label)}</button>`;
const panel = (title, inner, extra="") =>
  `<section class="card"><div class="card-title"><h2>${title}</h2>${extra}</div>${inner}</section>`;
function toast(text) {
  clearTimeout(toastTimer);
  $("#toast").textContent = text;
  $("#toast").hidden = false;
  toastTimer = setTimeout(()=>$("#toast").hidden=true,3500);
}
function showError(error) {
  if (error.status===401) return bootstrap();
  const box = dialog.open ? $("#modal-error") : notice;
  box.hidden = false;
  box.textContent = error.message || "操作失败，请稍后再试";
  if (error.status===409 && !dialog.open) box.insertAdjacentHTML("beforeend", button("重新加载","reload","text"));
  if (error.field && !dialog.open && data) {
    const id = groupFor(error.field);
    filter="";
    if (location.hash !== "#settings/"+id) location.hash = "settings/"+id;
    else render();
    setTimeout(() => {
      const el = document.querySelector(`[data-field="${error.field}"]`);
      if (el) {
        el.classList.add("invalid");
        el.scrollIntoView({block:"center"});
        el.querySelector("input,select,textarea")?.focus({preventScroll:true});
      }
    },80);
  }
}
async function api(endpoint, payload) {
  const init={headers:{"X-JavSP":"1"},cache:"no-store",signal:AbortSignal.timeout(15000)};
  if (payload!==undefined) {
    init.method="POST";
    init.headers["Content-Type"]="application/json";
    init.body=JSON.stringify(payload);
  }
  let result, reply;
  try {
    result = await fetch("/api/"+endpoint,init);
    reply = await result.json();
  } catch {
    throw Error("暂时无法连接，请检查网络或容器状态。未保存的修改仍在本页。");
  }
  if (!result.ok) throw Object.assign(Error(reply.error||"请求失败"),{status:result.status,field:reply.field});
  return reply;
}
function modal(title, content, ok, handler) {
  dialog.innerHTML=`<div class="modal-body"><h2 id="modal-title">${esc(title)}</h2>${content}
      <p id="modal-error" role="alert" hidden></p></div>
    <div class="actions">${button("取消","cancel","secondary")}${button(ok,"confirm")}</div>`;
  dialog.querySelector('[data-cmd="confirm"]').onclick=async e=>{
    if (busy) return;
    busy=true;
    e.currentTarget.disabled=true;
    const target=e.currentTarget;
    try {
      await handler();
      dialog.close();
    } catch (error) {
      if (error.status===409 || error.field) dialog.close();
      showError(error);
    } finally {busy=false; target.disabled=false;}
  };
  dialog.showModal();
}
function theme(mode) {
  if (mode==="auto") delete document.documentElement.dataset.theme;
  else document.documentElement.dataset.theme=mode;
  const text="主题 · "+({auto:"跟随系统",moon:"深色",sun:"浅色"})[mode];
  $("#theme").title=text;
  $("#theme").setAttribute("aria-label",text);
  $("#theme").innerHTML=icon(mode);
  $("#theme").onclick=()=>{
    const next={auto:"sun",sun:"moon",moon:"auto"}[mode];
    localStorage.setItem("theme",next);
    theme(next);
    toast($("#theme").title);
  };
}
theme(["auto","sun","moon"].find(m=>m===localStorage.getItem("theme"))||"auto");

function login(first) {
  dialog.close();
  data=null;
  savebar.hidden = $("nav").hidden = $("#logout").hidden = true;
  app.innerHTML=`<form id="login" class="card">
    <div class="badge-icon">${icon("lock")}</div>
    <h1>${first?"设置管理密码":"登录 JavSP"}</h1>
    <p class="muted">${first?"请从 Docker 日志复制最新的初始化码，也可从配置目录的 <code>.javsp-panel-pair</code> 读取。":"登录后可查看任务、调整整理设置。"}</p>
    ${first?'<label>初始化码<input name="pair" required autocomplete="off" autocapitalize="none" spellcheck="false"></label>':""}
    <label>管理密码<input name="password" type="password" minlength="8" maxlength="256" required placeholder="至少 8 个字符"
      autocomplete="${first?"new-password":"current-password"}"></label>
    ${first?'<label>确认密码<input type="password" required name="again" autocomplete="new-password"></label>':""}
    <button class="primary">${first?"完成设置":"登录"}${icon("right")}</button>
  </form>`;
  $("#login").onsubmit=async e=>{
    e.preventDefault();
    const form=e.target, submit=form.querySelector("button");
    const p=form.elements.password.value;
    if (first && p!==form.elements.again.value) return showError(Error("两次密码输入不一致"));
    submit.disabled=true;
    try {
      await api("login",{password:p,pairing:form.elements.pair?.value.trim()});
      await bootstrap();
    } catch(err) {showError(err);}
    finally {submit.disabled=false;}
  };
}
function adopt(settings) {
  data={...data,...settings, error:settings.error, field:settings.field};
  data.labels=Object.assign({},...Object.values(data.groups));
  data.sections=["常用设置",...Object.keys(data.groups)];
  draft=structuredClone(data.values);
  reset.clear();
  invalid.clear();
}
async function bootstrap() {
  if (loading) return;
  loading=true;
  notice.hidden=true;
  try {
    const session = await api("session");
    if (!session.authenticated) return login(session.first);
    const [settings, state]=await Promise.all([api("settings"),api("status")]);
    status=state;
    adopt(settings);
    $("nav").hidden=$("#logout").hidden=false;
    if (!location.hash) history.replaceState(null,"",data.first||data.error?"#settings":"#status");
    render();
  } catch (e) {
    showError(e);
    app.innerHTML=button("重试连接","retry","secondary");
  } finally {loading=false;}
}
function dirty() {
  if (!data) return [];
  return Object.keys(data.labels).filter(k=>reset.has(k)||invalid.has(k)||!same(draft[k],data.values[k]));
}
function form() {
  const changes={};
  for (const key of dirty()) if (!reset.has(key)) changes[key]=draft[key];
  return {revision:data.revision,changes,reset:[...reset],repair:Boolean(data.error)};
}
function timing(cfg=draft) {
  const labels={...data.timing};
  const service=status.running && status.current[MODE]==="service";
  const restart=service && [MODE,ROOT].some(k=>cfg[k]!==status.current[k]);
  for (const k in labels) {
    if (k==="web.port" || (status.running && k==="other.debug")) continue;
    if (!service) labels[k]="下次运行";
    else if (restart && k!=="service.scan_interval") labels[k]="重启整理服务";
  }
  return labels;
}
function duration(seconds) {
  return [Math.floor(seconds/60),seconds%60].map(x=>String(x).padStart(2,"0")).join(":");
}
function dashboard() {
  const s=status;
  const cfg=s.current[MODE]?s.current:data.values;
  const settings=s.running?cfg:data.values;
  const overview=[[ROOT,"扫描目录"],[OUTPUT,"输出目录"],[MOVE,"整理方式"],[MODEL,"翻译模型"],["concurrency.movies","影片并发"]];
  const count=s.success+s.failed, error=["error","blocked"].includes(s.state);
  const title=s.state==="done" && s.failed===0?"整理完成":names[s.state];
  const controls=[];
  if (s.state==="setup" || data.error) controls.push(button("前往设置","settings","primary","settings"));
  else if (!["blocked","pausing","restarting"].includes(s.state)) {
    if (s.running) {
      if (s.current[MODE]==="service" && s.pending.some(k=>[MODE,ROOT].includes(k)))
        controls.push(button("重启整理服务","restart","primary","history"));
      else if (s.current[MODE]==="service" && s.state==="idle")
        controls.push(button("立即扫描","scan","primary","search"));
      else if (s.state==="scanning")
        controls.push('<button class="primary" disabled>扫描中…</button>');
      controls.push(button("暂停整理","pause","secondary","pause"));
    } else if (s.state==="paused") {
      if (!s.rescan) controls.push(button(s.resume?"继续本批":"继续运行","continue","primary","play"));
      if (s.resume) controls.push(button("重新扫描","start","secondary","history"));
    } else {
      controls.push(button(s.state==="done"?"重新扫描":"开始运行","start","primary","play"));
      if (s.seconds!==null) controls.push(button("暂停退出","pause","secondary","pause"));
    }
  }
  const tasks = s.active.map(job=>`<li><b>${esc(job.movie)}</b><span>${esc(job.stage)}</span></li>`).join("");
  const failures = s.failures.map(job=>`<li><b>${esc(job.movie)}</b><span>${esc(job.reason)}</span></li>`).join("");
  const desc={
    setup:"首次使用，请先确认扫描目录和整理方式。",ready:"配置已保存，点击开始运行。",idle:"监听新影片，文件稳定后自动整理。",
    preparing:"正在检查运行资源，请稍候。",scanning:"正在查找符合条件的影片。",pausing:"已请求停止派发，等待在途任务安全结束。",
    restarting:"本批完成后自动重启整理服务。",running:"本批任务按顺序提交。",
    paused:s.rescan?"整理范围已改变，请重新扫描。":"Web 保持在线。重启容器会自动恢复运行。",
    done:s.total?"已释放本批资源。":"没有符合条件的影片。"
  };
  return `<div class="heading"><h1>整理状态</h1><span class="version">JavSP · ${esc(data.version)}</span></div>
    <div class="hero ${error?"alert":""}"><div class="hero-top">
      <div><span class="mode">${icon(cfg[MODE]==="service"?"pulse":"folder")}${human(MODE,cfg[MODE])}</span>
      <h2><i class="dot ${s.state}"></i>${esc(title)}</h2>
      <p>${esc(s.error || desc[s.state])}</p></div>
      <div class="actions">${controls.join("")}</div></div>
      <div class="metrics">${[["本批总数",s.total],["成功",s.success],["失败",s.failed],["剩余",Math.max(0,s.total-count)]].map(
        ([label,n])=>`<div><span>${label}</span><b>${n}</b></div>`).join("")}</div>
      <progress aria-label="已处理" value="${count}" max="${Math.max(s.total,1)}"></progress>
    </div>
    ${s.seconds!==null?`<div class="note ${s.seconds<60?"danger":""}">${icon("clock")}<span>Web 将在 <b>${duration(s.seconds)}</b> 后关闭</span>
        ${button("延长 10 分钟","extend","text")}</div>`:""}
    ${s.warnings?`<p class="note danger">本批有 ${s.warnings} 条清理提醒，请查看容器日志。</p>`:""}
    ${s.pending.length?panel("待生效设置",diffRows(s.pending,data.labels,s.current,s.desired,timing(s.desired))):""}
    <div class="columns">
      ${panel("当前任务",tasks?`<ul>${tasks}</ul>`:`<div class="empty">${icon("folder")}<p>暂无在途任务</p></div>`)}
      ${panel(s.running?"运行配置":data.first||data.error?"待确认配置":"已保存配置",`<ul class="overview">${overview.map(
        ([key,label])=>{
          const value=key===MOVE?methodLabel(settings):key===OUTPUT&&!settings[MOVE]?"原地整理":human(key,settings[key]);
          return `<li><span>${label}</span><b>${esc(value)}</b></li>`;
        }
      ).join("")}</ul>`,button("编辑","settings","text","settings"))}
    </div>${failures?panel("失败原因"+(s.failed>50?"（最近 50 条）":""),`<ul>${failures}</ul>`):""}`;
}

const groupFor = key => data.sections.findIndex(s=>data.groups[s]?.[key]);
const keysFor = i => i ? Object.keys(data.groups[data.sections[i]]) : common;
function tabs() {
  return data.sections.map((title,i)=>{
    if (!i) return "";
    const touched = keysFor(i).some(k=>dirty().includes(k));
    return `<a href="#settings/${i}" class="${i===section?"selected":""}">${icon(groupIcons[i])}${esc(title)}
      ${touched?"<i></i>":""}${icon("right")}</a>`;
  }).join("");
}
function settings() {
  return `<div class="heading"><h1>整理设置</h1><span class="version">JavSP · ${esc(data.version)}</span></div>
    ${data.first?'<div class="note">首次使用，请确认目录、整理方式和翻译模型。保存后可手动开始整理。</div>':""}
    ${data.error?`<div class="note danger">${esc(data.error)}。当前展示默认值。可以从历史恢复，或备份原文件后重新配置。</div>`:""}
    <div class="settings-grid ${section?"detail":""}">
      <aside>
        <label class="search">${icon("search")}<input type="search" id="search" value="${esc(filter)}" placeholder="搜索设置" aria-label="搜索设置"></label>
        ${button("详细设置","groups","secondary","settings")}
        <div class="categories"><a class="${!section?"selected":""}" href="#settings">${icon("settings")}常用设置</a>${tabs()}</div>
      </aside>
      <div class="editor"></div>
      <div class="mobile-menu card"><h2>详细设置</h2>${tabs()}</div>
    </div>`;
}
function renderEditor() {
  const query=filter.trim().toLowerCase();
  $(".settings-grid").classList.toggle("searching",!!query);
  const sections=query?data.sections.map((_,i)=>i).slice(1):[section];
  const changes=dirty();
  const effective={...data,timing:timing()};
  const html=sections.map(i=>{
    const list=keysFor(i).filter(k=>!query || (data.labels[k]+k+data.sections[i]).toLowerCase().includes(query));
    if (list.includes(LINK) && !list.includes(MOVE)) list.unshift(MOVE);
    if (!list.length) return "";
    const inputs=list.map(key=>field(key,effective,draft,changes,status)).join("");
    const back=section&&!query?`<a class="back" href="#settings" aria-label="返回常用设置">${icon("left")}</a>`:"";
    return panel(back+esc(data.sections[i]),inputs);
  }).join("");
  const template=!query && keysFor(section).some(templated);
  $(".editor").innerHTML=(html||'<div class="card empty">未找到匹配的配置项</div>')+
    (template?panel("整理预览",'<div id="sample" aria-live="polite">正在生成示例…</div>','<small>模拟影片</small>'):"");
  for (const [key,value] of invalid) {
    const input=app.querySelector(`input[data-key="${key}"]`);
    if (input) input.value=value;
  }
  if (template) {
    for (const el of document.querySelectorAll("[data-field]")) {
      const key=el.dataset.field;
      if (!templated(key) || data.locks[key] || el.classList.contains("inactive")) continue;
      const templates=key===DIR?`<div class="presets">
        <button data-preset="#整理完成/{actress}/[{num}] {title}">按演员</button>
        <button data-preset="#整理完成/{serial}/{num}">按系列</button>
        <button data-preset="#整理完成/{year}/{num}">按年份</button></div>`:"";
      el.querySelector(".field-input").insertAdjacentHTML("beforeend",`${templates}<details class="variables">
        <summary>插入变量</summary><div>${Object.entries(vars).map(([name,title])=>
        `<button data-insert="${name}">${title}</button>`).join("")}</div></details>`);
    }
    preview();
  }
}
function preview() {
  const num=++previewNumber;
  clearTimeout(previewTimer);
  const sample=$("#sample");
  if (!sample) return;
  previewTimer=setTimeout(async()=>{
    try {
      const {preview:p}=await api("preview",form());
      if (num!==previewNumber) return;
      sample.innerHTML=`<div class="tree"><strong>${icon("folder")}${esc(p.directory)}</strong>
        ${p.files.map(name=>`<div>${esc(name)}</div>`).join("")}</div>
        <ul><li>媒体库标题<b>${esc(p.title)}</b></li><li>分类<b>${esc(p.genres.join("、")||"无")}</b></li>
        <li>标签<b>${esc(p.tags.join("、")||"无")}</b></li></ul>`;
    } catch (err) {
      if (num===previewNumber) sample.textContent=err.message;
    }
  },300);
}
function bar() {
  const changes=dirty();
  const count=new Set(changes.map(k=>k===LINK?MOVE:k)).size;
  savebar.hidden=!count && !data.first && !data.error;
  document.body.classList.toggle("editing",!savebar.hidden);
  const label=data.error?"备份并重建":data.first?"保存初始配置":"保存配置";
  savebar.innerHTML=`<div class="wrap"><strong>${invalid.size?"请检查输入":count?"已修改 "+count+" 项":"未保存"}</strong>
    ${count?button("撤销","undo","text"):""}${button(label,"save")}</div>`;
  const labels=timing();
  for (const el of document.querySelectorAll("[data-field]")) {
    const key=el.dataset.field;
    const changed=changes.includes(key) || (key===MOVE && changes.includes(LINK));
    el.querySelector(".when").textContent=labels[key];
    const pending=el.querySelector(".pending");
    if (pending) pending.hidden=!(status.pending.includes(key) || (key===MOVE && status.pending.includes(LINK)));
    el.classList.toggle("changed",changed);
    el.classList.toggle("invalid",invalid.has(key));
    const restore=el.querySelector("[data-reset]");
    if (restore) restore.hidden=!invalid.has(key) && same(draft[key],data.defaults[key]) &&
      (key!==MOVE || same(draft[LINK],data.defaults[LINK]));
  }
}
async function showHistory() {
  app.innerHTML='<div class="heading"><h1>配置历史</h1></div><p class="muted">正在加载…</p>';
  try {
    historyItems=(await api("history")).items;
    if (page!=="history") return;
    const items=historyItems.map((item,i)=>{
      const label=new Date(item.time).toLocaleString("zh-CN",{hour12:false});
      const body=item.invalid?"原始配置有误，仅保留备份。":item.changes.length?
        diffRows(item.changes,data.labels,item.values,item.after):"未检测到可比较的字段差异。";
      return panel(esc(label),body,item.invalid?"":button("恢复修改前","restore-"+i,"text","history"));
    }).join("");
    app.innerHTML=`<div class="heading"><h1>配置历史</h1><small>最近 10 次修改</small></div>
      ${items||'<div class="card empty">'+icon("history")+'<h2>暂无修改记录</h2><p>修改已有设置后，原配置会自动备份。</p></div>'}`;
  } catch(error) {showError(error);}
}
function render() {
  if (!data) return;
  const [tab,sub]=location.hash.slice(1).split("/");
  page=["settings","history"].includes(tab)?tab:"status";
  section=data.sections[Number(sub)]?Number(sub):0;
  document.querySelectorAll("nav a").forEach(a=>a.classList.toggle("selected",a.hash==="#"+page));
  if (page==="status") app.innerHTML=dashboard();
  if (page==="settings") {
    app.innerHTML=settings();
    renderEditor();
  }
  if (page==="history") showHistory();
  bar();
}
async function confirmSave() {
  if (invalid.size) throw Object.assign(Error("请修正标出的输入项"),{field:invalid.keys().next().value});
  const payload=form();
  const {values}=await api("preview",payload);
  if (!data || dialog.open || invalid.size || !same(payload,form())) return toast("设置已变化，请重新确认");
  const changes=dirty();
  const labels=timing(values);
  async function save() {
    const saved=await api("save",payload);
    const initial=data.first||data.error;
    adopt(saved.settings);
    status=saved.status;
    notice.hidden=true;
    if (initial) location.hash="status";
    render();
    toast(status.pending.length || status.error?"已保存，生效情况见状态页":"配置已保存");
  }
  if (!data.error && !data.first && changes.length && !["pausing","restarting","blocked"].includes(status.state)
      && changes.every(k=>labels[k]==="立即生效")) {
    busy=app.inert=true;
    try {await save();} finally {busy=app.inert=false;}
    return;
  }
  const details=diffRows(changes,data.labels,data.values,values,labels);
  const note=data.error?"此次会备份并替换损坏的配置文件，请确认已检查所有设置。":
    data.first?"首次保存后，本次容器会等待你点击运行。下次启动会自动运行。":
    "保存后，当前批次继续使用原整理规则。";
  const risk=values[MOVE] && !values[LINK] && values[MODE]==="batch" &&
    (data.first || data.error || changes.some(k=>[MOVE,LINK,MODE,ROOT,OUTPUT,DIR,SIZE].includes(k)));
  modal("确认保存",`<p class="muted">${note}</p>${risk?'<p class="note danger">批处理移动整理可能清理来源残留，即使没有待处理影片。</p>':""}
    ${details||diffRows([MODE,ROOT,OUTPUT,MOVE,LINK,MODEL],data.labels,data.defaults,values,timing())}`,"确认保存",save);
}
async function action(cmd) {
  if (cmd==="pause") return sendAction(cmd);
  if (dirty().length || data.first || data.error) return toast("请先保存或撤销修改");
  if (cmd==="scan") {
    busy=true;
    try {await sendAction(cmd);} finally {busy=false;}
    return;
  }
  const isResume=cmd==="continue" && status.resume;
  const batch=data.values[MODE]==="batch";
  const text=isResume?"重新核对文件后，仅继续处理本批剩余影片。":
    cmd==="restart"?"当前批次完成后，按已保存的配置重启整理服务。":
    batch?"本次将重新扫描输入目录，硬链接和原地整理可能再次遇到已处理的影片。":"启动时先检查已有影片，随后监听新文件。";
  const risk=batch && !isResume && data.values[MOVE] && !data.values[LINK];
  modal(isResume?"继续本批":cmd==="restart"?"重启整理服务":"确认运行",
    `<p>${text}</p><p class="note">${esc(data.values[ROOT])} · ${methodLabel(data.values)}</p>
    ${risk?'<p class="warning">将移动源文件，并可能清理过小影片、未识别文件及其他残留，包括空扫描的情况。</p>':""}`,
    "确认",()=>sendAction(cmd));
}
async function sendAction(command) {
  status=await api("action",{command,revision:data.revision});
  if (page==="status") app.innerHTML=dashboard();
  toast(command==="scan"?"已请求立即扫描":"已提交操作");
}

function update(k,v) {
  reset.delete(k);
  invalid.delete(k);
  draft[k]=v;
}
function activity() {
  if (data && status?.seconds!=null && Date.now()-lastActivity>12000) {
    lastActivity=Date.now();
    api("activity",{}).catch(()=>{});
  }
}
function setDefault(k) {
  for (const key of k===MOVE?[MOVE,LINK]:[k]) {
    update(key,data.defaults[key]);
    if (data.custom.includes(key)) reset.add(key);
  }
}
app.addEventListener("input",event=>{
  const el=event.target, key=el.dataset.key;
  if (el.id==="search") {
    filter=el.value;
    renderEditor();
    bar();
    return;
  }
  if (!data || !key) return;
  try {
    const value=parseInput(el,data);
    if (key===MOVE) {
      update(MOVE,value!=="local");
      update(LINK,value==="link");
    } else update(key,value);
  } catch {
    invalid.set(key,el.value);
  }
  if (el.tagName==="SELECT" || el.classList.contains("switch")) renderEditor();
  else preview();
  bar();
});
document.addEventListener("click",async event=>{
  const target=event.target.closest("button,a");
  if (!target || busy) return;
  const {cmd,step,insert,preset,reset:key,clear}=target.dataset;
  if (target.localName==="a") {
    filter="";
    if (target.hash===location.hash) render();
    return;
  }
  if (cmd==="cancel") return dialog.close();
  if (cmd==="retry") return bootstrap();
  if (!data) return;
  try {
    if (target.id==="logout") {
      modal("退出登录","<p>当前页面未保存的修改将丢失。整理任务仍会继续运行。</p>","退出",async()=>{
        await api("logout",{});
        draft=null;
        historyItems=[];
        filter="";
        login(false);
      });
    } else if (cmd==="save") {
      target.disabled=true;
      try {await confirmSave();} finally { target.disabled=false; }
    } else if (cmd==="groups") $(".mobile-menu").scrollIntoView({block:"start"});
    else if (cmd==="settings") location.hash="settings";
    else if (cmd==="extend") {
      await api("activity",{});
      await refresh();
      toast("已重新计时");
    } else if (cmd==="reload") modal("重新加载设置","<p>会放弃未保存的修改并读取最新配置。</p>","重新加载",bootstrap);
    else if (cmd==="undo") {
      adopt(data);
      notice.hidden=true;
      render();
      toast("已撤销本页和其他分组的修改");
    } else if (cmd?.startsWith("restore-")) {
      if (dirty().length) return toast("请先保存或撤销修改");
      const item=historyItems[Number(cmd.slice(8))];
      const payload={revision:data.revision,restore:item.name};
      const {values}=await api("preview",payload);
      const changes=Object.keys(values).filter(k=>!same(values[k],data.values[k]) || k===PROXY && values[k]);
      modal("恢复保存前的配置",`<p>将备份当前文件，恢复后不会自动启动新批次。已隐藏的代理信息也会一起恢复。</p>
        ${diffRows(changes,data.labels,data.values,values,timing(values))}`,"确认恢复",async()=>{
        const result=await api("save",payload);
        adopt(result.settings);
        status=result.status;
        render();
        toast("已恢复配置");
      });
    } else if (["pause","start","continue","restart","scan"].includes(cmd)) await action(cmd);
    else if (key||clear) {
      if (key) setDefault(key);
      else update(clear,null);
      renderEditor();
      bar();
    } else if (step) {
      const el=target.parentNode.querySelector("input");
      el.stepUp(Number(step));
      el.dispatchEvent(new Event("input",{bubbles:true}));
    } else if (insert||preset) {
      const el=target.closest(".field-input").querySelector("input,textarea");
      if (preset) el.value=preset;
      else el.setRangeText("{"+insert+"}",el.selectionStart,el.selectionEnd,"end");
      el.dispatchEvent(new Event("input",{bubbles:true}));
      el.focus();
    }
  } catch (error) {showError(error);}
});
window.addEventListener("hashchange",()=>{
  filter="";
  render();
  window.scrollTo(0,0);
});
window.addEventListener("beforeunload",event=>{
  if (dirty().length) {
    event.preventDefault();
    event.returnValue="";
  }
});
for (const type of ["pointerdown","keydown","input"]) window.addEventListener(type,activity,{passive:true});
let refreshing=false;
async function refresh() {
  if (!data || document.hidden || refreshing || loading) return;
  refreshing=true;
  try {
    const fresh=await api("status");
    if (!data || dialog.open) return;
    const changed=!same(fresh,status);
    const timingChanged=fresh.running!==status.running || !same(fresh.pending,status.pending) || !same(fresh.current,status.current);
    status=fresh;
    if (page==="settings" && timingChanged) bar();
    if (changed && page==="status") {
      const focus=app.contains(document.activeElement) ? document.activeElement.dataset.cmd : null;
      app.innerHTML=dashboard();
      if (focus) app.querySelector(`[data-cmd="${focus}"]`)?.focus({preventScroll:true});
    }
    if (!online) {
      online=true;
      $("#connection").textContent="";
      toast("已重新连接");
    }
  } catch(error) {
    if (error.status===401) return bootstrap();
    online=false;
    $("#connection").textContent="连接已断开";
  } finally {refreshing=false;}
}
document.addEventListener("visibilitychange",refresh);
setInterval(refresh,2000);
bootstrap();
