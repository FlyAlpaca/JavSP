// 表单只持有编辑值，字段默认值、覆盖来源和生效规则由服务端提供。
export const esc = text => String(text ?? "").replace(/[&<>"']/g, c =>
  ({"&":"&amp;", "<":"&lt;", ">":"&gt;", '"':"&quot;", "'":"&#39;"})[c]);
export const icon = name => `<svg aria-hidden="true"><use href="/assets/icons.svg#${name}"/></svg>`;
export const same = (a, b) => JSON.stringify(a) === JSON.stringify(b);
export const MOVE = "summarizer.move_files", LINK = "summarizer.path.hard_link";
export const OUTPUT = "summarizer.path.output_directory";
export const DIR = "summarizer.path.output_folder_pattern", MODEL = "translator.model";
export const MODE = "service.mode", ROOT = "scanner.input_directory", PROXY = "network.proxy_server";
export const ENGINE = "summarizer.cover.crop.engine", EXTRAS = "summarizer.extra_fanarts.enabled";
export const SIZE = "scanner.minimum_size", INTERVAL = "service.scan_interval";
export const common = [MODE, INTERVAL, ROOT, OUTPUT, MOVE, "summarizer.match_subtitles", "scanner.skip_nfo_dir", EXTRAS, MODEL];
export const groupIcons = ["settings","folder","tag","doc","image","language","globe","tag","chip","settings","system"];
export const method = v => !v[MOVE] ? "local" : v[LINK] ? "link" : "move";
const methods = {move:"移动整理", link:"硬链接整理", local:"原地整理"};
export const methodLabel = v => methods[method(v)];
const choices = {
  [MODE]: {batch:"批量整理", service:"常驻监听"},
  [MODEL]: {hy_mt2_7b_q4_k_m:"Hy-MT2 7B", hy_mt2_1_8b_q4_k_m:"Hy-MT2 1.8B"},
  [ENGINE]: {"":"默认裁剪", slimeface:"Slimeface"},
  "r18dev.update_interval": {weekly:"每周",monthly:"每月",quarterly:"每季度",yearly:"每年"}
};
const notes = {
  [ROOT]: "填写容器内路径，例如 /media。不要使用宿主机路径。",
  [INTERVAL]: "设为 0 关闭定时扫描，仍监听文件事件。",
  [OUTPUT]: "留空跟随扫描目录。独立挂载时填写容器内路径，例如 /output。",
  [DIR]: "相对于输出目录。未指定输出目录时以扫描目录为准。",
  [PROXY]: "替换时输入完整地址，原地址不会回显。支持 HTTP、HTTPS 和 SOCKS5。",
  [SIZE]: "仅处理达到门槛的文件。批处理移动整理可能清理更小的文件。",
  "scanner.skip_nfo_dir": "只影响扫描，不能保护目录中的残留文件免于清理。",
  "scanner.ignored_folder_name_pattern": "每行一条。默认的 ^\\. 只用于扫描，其余排除规则也用于清理。",
  "scanner.ignored_id_pattern": "每行一条。错误的规则可能影响番号识别。",
  "network.retry": "每个封面地址的总尝试次数。0 和 1 都只尝试一次。",
  "concurrency.movies": "同时准备的影片数，文件提交仍然串行。",
  "concurrency.images": "封面与剧照共享下载额度。",
  "summarizer.filemove_log": "启用后在扫描目录记录 filemove.log。",
  "summarizer.nfo.custom_tags_fields": "每行一条。数据库原有类别会自动追加到标签。",
  "summarizer.nfo.custom_genres_fields": "每行一条。留空时不添加自定义分类。",
  "summarizer.path.length_by_byte": "文件系统单个目录、文件名的限制仍会单独检查。",
  "r18dev.update_interval": "根据上次成功导入时间判断。修改周期不会强制下载。",
  "r18dev.required_keys": "缺少任一选中字段时跳过该影片并报告失败。",
  "translator.auto_download": "关闭后请在模型目录提前放置所选模型。",
  "translator.model_dir": "使用容器内模型目录，默认 /app/models。",
  "web.port": "修改后需重启容器并核对端口映射。18080 已预留给翻译服务。",
  "other.debug": "输出更详细的运行日志。",
  "translator.runtime.n_gpu_layers": "默认 CPU 镜像不提供 GPU 加速。"
};
const keys = {
  dvdid:"正式番号",cid:"内容编号",url:"链接",plot:"简介",cover:"封面",big_cover:"高清封面",genre:"分类",
  genre_id:"分类编号",genre_norm:"归一分类",score:"评分",title:"标题",ori_title:"原标题",magnet:"磁力链接",
  serial:"系列",actress:"演员",actress_pics:"演员图片",director:"导演",duration:"时长",producer:"制作商",
  publisher:"发行商",uncensored:"打码情况",publish_date:"发行日期",preview_pics:"剧照",preview_video:"预告片"
};
export const vars = {num:"番号",title:"标题",actress:"演员",serial:"系列",year:"年份",director:"导演",producer:"制作商",
  publisher:"发行商",date:"日期",rawtitle:"原标题",censor:"打码情况",score:"评分",genre:"分类",label:"前缀"};
export const templated = k => k.endsWith("_pattern") && !k.startsWith("scanner.") && !k.includes(".crop.")
  || k.startsWith("summarizer.nfo.custom_");
const duration = k => k === "network.timeout" || k === "summarizer.extra_fanarts.scrap_interval";
function seconds(value) {
  const m = /^P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:([\d.]+)S)?)?$/.exec(value);
  return m ? (+m[1]||0)*86400 + (+m[2]||0)*3600 + (+m[3]||0)*60 + (+m[4]||0) : value;
}
function units(k, v) {
  if (k === SIZE) {
    for (const [n,u] of [[1048576,"MiB"],[1024,"KiB"],[1,"B"]]) if (v%n === 0) return [v/n, u, n];
  }
  if (k === INTERVAL) return v%60 === 0 ? [v/60,"分钟",60] : [v,"秒",1];
  if (duration(k)) return [seconds(v),"秒",1];
  return [v,"",1];
}
export function human(k, v) {
  if (k === OUTPUT && !v) return "跟随扫描目录";
  if (k === PROXY) return v ? "已设置（隐藏）" : "未设置";
  if (choices[k]) return choices[k][v ?? ""] ?? v;
  if (Array.isArray(v)) return v.map(x => k==="r18dev.required_keys" ? keys[x] || x : x).join("、") || "空";
  if (typeof v === "boolean") return v ? "开启" : "关闭";
  if (k === SIZE || duration(k) || k === INTERVAL) return units(k,v).slice(0,2).join(" ");
  return v === "" ? "空" : v;
}
export function diffRows(list, labels, a, b, timing) {
  // 编辑器把移动和硬链接合并成一个选择框，历史记录只返回改动过的值。
  const fields = new Set(list.map(k => k===LINK ? MOVE : k));
  const after = {...a,...b};
  const describe = (key, values) => key===MOVE ? methodLabel(values) : human(key,values[key]);
  return [...fields].map(key => `<div class="diff"><strong>${esc(labels[key])}</strong>
    ${timing ? `<small>${esc(timing[key])}</small>` : ""}
    <div>${esc(describe(key,a))} <span aria-label="改为">→</span> <b>${esc(describe(key,after))}</b></div></div>`).join("");
}
function select(k, v, items, label, disabled) {
  return `<select data-key="${k}" aria-label="${esc(label)}" ${disabled}>${Object.entries(items).map(([val,title]) =>
    `<option value="${esc(val)}" ${val===(v??"")?"selected":""}>${esc(title)}</option>`).join("")}</select>`;
}
function input(k, v, label, cfg, disabled) {
  const attrs = `data-key="${k}" aria-label="${esc(label)}" ${disabled}`;
  if (k === OUTPUT) return `<input type="text" ${attrs} spellcheck="false" placeholder="默认跟随扫描目录" value="${esc(v)}">`;
  if (k === MOVE) return select(k, method(cfg), methods, label, disabled);
  if (choices[k]) return select(k,v,choices[k],label,disabled);
  if (k === PROXY) return `<div class="proxy"><input type="password" autocomplete="new-password" spellcheck="false"
    placeholder="${v === true ? "已设置，留空保持原值" : "输入新代理地址"}" value="${esc(typeof v === "string" ? v : "")}" ${attrs}>
    <button class="secondary" data-clear="${k}" ${disabled}>关闭代理</button></div>`;
  if (typeof v === "boolean") return `<input type="checkbox" class="switch" role="switch" ${attrs} ${v?"checked":""}>`;
  if (typeof v === "number" || duration(k)) {
    const [n,unit,factor] = units(k,v);
    const float = duration(k) || /^translator\.generation\.(temperature|repeat_penalty|top_p)$/.test(k);
    const stepper = /^concurrency\.|^network\.retry$/.test(k);
    const step = delta => `<button class="plain" data-step="${delta}" aria-label="${delta>0?"增加":"减少"}${esc(label)}"
       ${disabled}>${delta>0?"+":"−"}</button>`;
    return `<div class="numeric">${stepper ? step(-1):""}<input type="number" step="${float?"any":1}" min="0"
      inputmode="${float?"decimal":"numeric"}" data-factor="${factor}" value="${esc(n)}" ${attrs}>
      ${unit ? `<small>${unit}</small>` : ""}${stepper ? step(1):""}</div>`;
  }
  if (k === "summarizer.censor_options_representation") return v.map((text, i) =>
    `<label class="triple">${["无码","有码","未知"][i]}<input data-index="${i}" ${attrs} value="${esc(text)}"></label>`).join("");
  if (k === "scanner.filename_extensions") return `<input ${attrs} value="${esc(v.join(" "))}" spellcheck="false">`;
  if (Array.isArray(v) || k === DIR) return `<textarea rows="${Array.isArray(v) ? Math.min(6,Math.max(v.length,2)) : 2}"
    ${attrs} spellcheck="false">${esc(Array.isArray(v)?v.join("\n"):v)}</textarea>`;
  return `<input type="text" ${attrs} spellcheck="false" value="${esc(v)}">`;
}
export function field(k, data, cfg, dirty, status) {
  if (k === LINK) return "";
  const v = cfg[k], label = data.labels[k], isMethod = k === MOVE;
  const lock = data.locks[k] || (isMethod && data.locks[LINK]);
  const inactive = (k === INTERVAL && cfg[MODE] !== "service") ||
    (!cfg[MOVE] && [OUTPUT,DIR,"summarizer.path.basename_pattern","summarizer.match_subtitles"].includes(k)) ||
    (!cfg[EXTRAS] && k === "summarizer.extra_fanarts.scrap_interval") ||
    (!cfg[ENGINE] && k === "summarizer.cover.crop.on_id_pattern");
  const disabled = lock || inactive ? "disabled" : "";
  const changed = dirty.includes(k) || (isMethod && dirty.includes(LINK));
  const pending = status.pending.includes(k) || (isMethod && status.pending.includes(LINK));
  const wide = !(choices[k] || isMethod || typeof v === "number" || typeof v === "boolean" && k !== PROXY || duration(k));
  let note = notes[k] || "";
  if (isMethod) note = {move:cfg[MODE]==="batch"?"移动源文件。即使没有影片，批处理也可能清理过小视频、字幕及其他残留。":"移动源文件，常驻模式仅尝试移除本批移空的来源目录。",
    link:"保留源文件。不支持硬链接或跨设备时复制。",local:"影片、字幕保留在原地。建议每部影片放在独立目录。"}[method(cfg)];
  if (k===MODEL) {
    const m=data.models[v];
    note = `约 ${(m.size/1e9).toFixed(1)} GB · ${v === data.values[k] && cfg["translator.model_dir"]===data.values["translator.model_dir"] && m.cached?
      "检测到同大小缓存，启动时校验" : "首次下载请预留约两倍空间"}`;
  }
  if (k===ENGINE && !data.slimeface) note="当前镜像未安装 Slimeface，选择后将回退为默认裁剪。";
  if (k==="scanner.filename_extensions") note="用空格或逗号分隔，自动补齐前导点。";
  if (inactive) note = "当前设置组合下不使用此项。";
  const controls = k==="r18dev.required_keys" ? `<div class="checks">${data.metadata.map(x =>
    `<label><input type="checkbox" data-key="${k}" value="${esc(x)}" ${disabled} ${v.includes(x)?"checked":""}>${esc(keys[x]||x)}</label>`
  ).join("")}</div>` : input(k,v,label,cfg,disabled);
  const fallback = isMethod ? methodLabel(data.defaults) : human(k,data.defaults[k]);
  const showValue = !templated(k) && !Array.isArray(data.defaults[k]) && String(fallback).length<=12;
  const resetLabel = showValue ? `恢复默认 (${fallback})` : "恢复默认";
  return `<div class="field ${wide?"wide":""} ${inactive?"inactive":""} ${changed?"changed":""}" data-field="${k}">
    <div class="caption"><strong>${esc(label)}</strong>
      <span class="when">${esc(data.timing[k])}</span>
      ${lock?`<small>${icon("lock")}${esc(lock)}覆盖</small>`:`<small class="pending" ${pending?"":"hidden"}>待生效</small>`}
      ${!lock && !inactive?`<button class="text" data-reset="${k}" hidden>${esc(resetLabel)}</button>`:""}
      ${note?`<p class="${isMethod && method(cfg)==="move" && cfg[MODE]==="batch"?"warning":""}">${esc(note)}</p>`:""}
    </div>
    <div class="field-input">${controls}</div>
  </div>`;
}
export function parseInput(el, data) {
  const k=el.dataset.key, v=el.value;
  if (el.type==="number") {
    if (!v || !el.validity.valid) throw Error("请填写有效数字");
    const n=el.valueAsNumber * Number(el.dataset.factor);
    if (!Number.isFinite(n)) throw Error("数值超出范围");
    return duration(k) ? `PT${n}S` : n;
  }
  if (k==="r18dev.required_keys") return [...el.closest(".checks").querySelectorAll(":checked")].map(x=>x.value);
  if (el.type==="checkbox") return el.checked;
  if (k===PROXY && !v) return data.values[k];
  if (k===OUTPUT) return v.trim() || null;
  if (k===ENGINE) return v || null;
  if (k==="scanner.filename_extensions") return v.split(/[\s,，]+/).filter(Boolean);
  if (el.dataset.index) return [...el.closest(".field-input").querySelectorAll("input")].map(x=>x.value);
  if (Array.isArray(data.defaults[k])) return v.split("\n").map(x=>x.trim()).filter(Boolean);
  return v;
}
