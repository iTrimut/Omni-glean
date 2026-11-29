"use strict";
const $ = id => document.getElementById(id);
const sourceLabel = source => ({tonghuashun:"同花顺",ths:"同花顺",douyin:"抖音"}[source] || source || "归档");
const isThs = source => source === "tonghuashun" || source === "ths";
const state = {entries:[], selected:null, source:"all", search:"", date:"", sort:"newest", changesOnly:false, changes:new Map(), version:null, loading:false, healthLoading:false, loaded:false, gallery:[], imageIndex:0};
try { state.selected = localStorage.getItem("yeren-reader-selected"); } catch (_) {}
const pictureIcon = '<svg viewBox="0 0 24 24" aria-hidden="true"><rect x="3" y="3" width="18" height="18" rx="2"/><circle cx="8" cy="8" r="1.5"/><path d="m3 17 5-5 4 4 4-6 5 7"/></svg>';

function element(tag, className, text) {
  const item = document.createElement(tag);
  if (className) item.className = className;
  if (text !== undefined) item.textContent = text;
  return item;
}
function dateObject(value) { const valueDate = new Date(value); return Number.isNaN(valueDate.getTime()) ? null : valueDate; }
function displayDate(value, full = false) {
  const date = dateObject(value);
  if (!date) return "时间未记录";
  return new Intl.DateTimeFormat("zh-CN", {timeZone:"Asia/Shanghai",year:full?"numeric":undefined,month:"2-digit",day:"2-digit",hour:"2-digit",minute:"2-digit",hour12:false}).format(date).replaceAll("/", ".");
}
function dayKey(value) {
  const date = dateObject(value);
  return date ? new Intl.DateTimeFormat("en-CA",{timeZone:"Asia/Shanghai",year:"numeric",month:"2-digit",day:"2-digit"}).format(date) : "";
}
function titleOf(entry) {
  const title = (entry.title || "").trim();
  if (title) return title;
  const line = (entry.text || "").split(/\n/).find(value => value.trim());
  return line ? line.trim().slice(0,90) : "这条内容没有文字标题";
}
function selectedEntry() { return state.entries.find(entry => entry.key === state.selected); }
function filteredEntries() {
  const query = state.search.toLocaleLowerCase();
  return state.entries.filter(entry => {
    const sourceMatches = state.source === "all" || (state.source === "tonghuashun" ? isThs(entry.source) : entry.source === state.source);
    return sourceMatches && (!state.date || dayKey(entry.published_at) === state.date) && (!state.changesOnly || state.changes.has(entry.key)) && (!query || `${entry.title}\n${entry.text}\n${entry.author}`.toLocaleLowerCase().includes(query));
  }).sort((a,b) => {
    const result = (dateObject(a.published_at)?.getTime() || 0) - (dateObject(b.published_at)?.getTime() || 0) || a.key.localeCompare(b.key);
    return state.sort === "oldest" ? result : -result;
  });
}
function updateNavigation() {
  $("count-all").textContent = state.entries.length;
  $("count-ths").textContent = state.entries.filter(entry => isThs(entry.source)).length;
  $("count-dy").textContent = state.entries.filter(entry => entry.source === "douyin").length;
  $("count-changes").textContent = state.changes.size;
  $("archive-days").textContent = new Set(state.entries.map(entry => dayKey(entry.published_at)).filter(Boolean)).size;
  document.querySelectorAll("[data-source]").forEach(button => button.classList.toggle("active", !state.changesOnly && button.dataset.source === state.source));
  $("changes-filter").classList.toggle("active", state.changesOnly);
  $("list-eyebrow").textContent = state.changesOnly ? "本次阅读期间的变化" : state.source === "all" ? "全部平台" : sourceLabel(state.source);
  $("list-title").textContent = state.changesOnly ? "最近变化" : "内容时间线";
  $("clear-date").hidden = !state.date;
  $("clear-compact-date").hidden = !state.date;
  $("date").value = state.date; $("compact-date").value = state.date;
  const dates = state.entries.map(entry => dayKey(entry.published_at)).filter(Boolean).sort();
  $("date").min = dates[0] || ""; $("date").max = dates.at(-1) || "";
  $("compact-date").min = dates[0] || ""; $("compact-date").max = dates.at(-1) || "";
  $("change-toast").hidden = !state.changes.size || state.changesOnly;
  $("change-toast").querySelector("span").textContent = `${state.changes.size} 条内容有变化`;
}
function renderList(preserveScroll = true) {
  const list = $("entry-list"), scroll = preserveScroll ? list.scrollTop : 0;
  const entries = filteredEntries();
  $("filtered-count").textContent = `${entries.length} 条`;
  $("list-context").textContent = state.date ? `${state.date.replaceAll("-", ".")} 的内容` : state.search ? "搜索结果" : "按发布时间排列";
  list.replaceChildren();
  if (!entries.length) {
    const empty = element("div","list-empty");
    empty.append(element("span","empty-symbol","—"));
    empty.append(element("p","",state.entries.length ? state.changesOnly ? "还没有新的内容变化" : "没有匹配的内容" : "归档还没有内容"));
    empty.append(element("small","",state.entries.length ? "试试其他平台、日期或关键词。" : "桌面 Markdown 归档更新后会自动出现。"));
    list.append(empty);
  }
  for (const entry of entries) {
    const card = element("button","entry-card" + (entry.key === state.selected ? " selected" : ""));
    card.type = "button"; card.dataset.key = entry.key; card.setAttribute("aria-pressed",String(entry.key === state.selected));
    const meta = element("div","card-meta"), source = element("span","card-source"+(isThs(entry.source)?"":" dy"));
    source.append(element("i","source-dot"),document.createTextNode(sourceLabel(entry.source)));
    const time = element("time","",displayDate(entry.published_at)); time.dateTime=entry.published_at;
    meta.append(source,time);
    card.append(meta,element("h3","card-title",titleOf(entry)));
    const titleText = titleOf(entry), original = (entry.text || "").trim();
    const excerpt = original.startsWith(titleText) ? original.slice(titleText.length).trim() : original;
    card.append(element("p","card-excerpt",excerpt || (entry.image_count ? "包含配图，打开查看原文。" : "查看这条作品的说明与原文链接。")));
    const footer = element("div","card-footer");
    footer.append(element("span","",`${original.length.toLocaleString("zh-CN")} 字`));
    if (entry.image_count) { const image = element("span","image-indicator"); image.innerHTML=pictureIcon; image.append(document.createTextNode(`${entry.image_count} 张`)); footer.append(image); }
    if (state.changes.has(entry.key)) {const kind=state.changes.get(entry.key);footer.append(element("span","change-badge"+(kind==="new"?" new":""),kind==="new"?"新增内容":"内容已更新"));}
    card.append(footer); card.addEventListener("click",()=>selectEntry(entry.key,true)); list.append(card);
  }
  list.scrollTop=scroll;
}
function renderReader(preserveScroll = false) {
  const entry = selectedEntry(), scroll = preserveScroll ? $("reader-pane").scrollTop : 0;
  $("reader").hidden=!entry; $("reader-empty").hidden=Boolean(entry);
  if (!entry) return;
  $("detail-source").textContent=sourceLabel(entry.source); $("detail-source").className="source-tag"+(isThs(entry.source)?" ths":"");
  $("detail-date").textContent=displayDate(entry.published_at,true);
  $("detail-title").textContent=titleOf(entry);
  $("detail-author").textContent=entry.author || "未知作者";
  $("detail-time").textContent=`${displayDate(entry.published_at,true)} 发布`;
  $("detail-length").textContent=`${(entry.text || "").length.toLocaleString("zh-CN")} 字`;
  const text=(entry.text || "").trim();
  $("detail-text").textContent=text || "此作品没有文字说明，可通过原文链接查看。";
  $("detail-text").classList.toggle("no-text",!text);
  const change=state.changes.get(entry.key); $("detail-change").hidden=!change; $("detail-change").textContent=change==="new"?"新增内容":"内容已更新"; $("detail-change").classList.toggle("new",change==="new");
  $("original-link").hidden=!entry.url;
  if(entry.url) $("original-link").href=entry.url; else $("original-link").removeAttribute("href");
  $("detail-modified").textContent=entry.modified_at?`最近归档更新于 ${displayDate(entry.modified_at,true)}`:"";
  $("detail-image-count").textContent=entry.image_count?String(entry.image_count):"";
  state.gallery=entry.media || [];
  const grid=$("detail-images");grid.replaceChildren();grid.classList.toggle("single",state.gallery.length===1);
  state.gallery.forEach((image,index)=>{
    const button=element("button","image-button");button.type="button";button.setAttribute("aria-label",`放大查看第 ${index+1} 张配图`);
    const img=element("img");img.loading="lazy";img.alt=`${titleOf(entry)} · 配图 ${index+1}`;img.src=mediaUrl(image);
    img.addEventListener("error",()=>{button.classList.add("failed");button.replaceChildren(document.createTextNode("这张配图暂时无法打开"));button.disabled=true;});
    button.append(img);button.addEventListener("click",()=>openImage(index));grid.append(button);
  });
  const missing=entry.unavailable_images || 0;
  $("image-empty").hidden=Boolean(state.gallery.length && !missing);
  $("image-empty").textContent=missing?`还有 ${missing} 张配图暂未保存在本机，保存后会自动显示。`:"这条内容没有配图。";
  $("reader-pane").scrollTop=scroll;
}
function selectEntry(key,fromUser=false) {
  state.selected=key;
  try{localStorage.setItem("yeren-reader-selected",key);}catch(_){}
  if(fromUser)document.body.classList.add("mobile-reading");
  renderList();renderReader();
}
function applyFilters() {
  const visible=filteredEntries();
  if(!visible.some(entry=>entry.key===state.selected))state.selected=visible[0]?.key || null;
  updateNavigation();renderList(false);renderReader(false);
}
function mediaUrl(image) {return `/media?path=${encodeURIComponent(image.path)}&v=${encodeURIComponent(image.version || "")}`;}
function openImage(index){state.imageIndex=index;updateLightbox();if(!$("image-dialog").open)$("image-dialog").showModal();}
function updateLightbox(){const image=state.gallery[state.imageIndex];if(!image)return;$("lightbox-image").src=mediaUrl(image);$("lightbox-image").alt=`${titleOf(selectedEntry())} · 第 ${state.imageIndex+1} 张配图`;$("lightbox-caption").textContent=`${titleOf(selectedEntry())}　${state.imageIndex+1} / ${state.gallery.length}`;$("previous-image").disabled=state.imageIndex===0;$("next-image").disabled=state.imageIndex===state.gallery.length-1;}
function setSync(message,error=false){$("sync-status").classList.toggle("error",error);$("sync-status").querySelector("span").textContent=message;}
function deliveryMessage(data){
  if(!data?.available)return "微信：状态未确认";
  const status=data.forwarding || {}, pending=Number(status.pending) || 0, waiting=Number(status.awaiting_confirmation) || 0;
  const label=status.configuration==="disabled" ? "已停用" :
    ({paused:"已暂停",waiting:"等待确认",queued:"待发送",sent:"服务商报告发送成功",idle:"无待发送",unknown:"状态待核对"})[status.state] || "状态未确认";
  const details=[];
  if(waiting)details.push(`${waiting} 篇待确认`);
  if(!waiting && status.unconfirmed_events)details.push(`${status.unconfirmed_events} 条通知待确认`);
  if(pending>waiting)details.push(`${pending-waiting} 篇待发送`);
  if(status.overdue)details.push("超过 10 分钟未确认");
  if(status.image_reference)details.push(`${status.image_reference} 张仅含图片外链，显示待核对`);
  if(status.image_unavailable)details.push(`${status.image_unavailable} 张本地图片未上传`);
  if(status.quarantined)details.push(`${status.quarantined} 条内容已隔离，需检查`);
  if(status.revision_conflicts)details.push(`${status.revision_conflicts} 篇内容部分发送后发生修改，需人工处理`);
  if(status.redacted_text)details.push(`${status.redacted_text} 条内容隐藏了本机路径或内网地址`);
  const channel=status.channel==="xtuis"?"虾推啥":"微信";
  return `${channel}：${label}${details.length?" · "+details.join("，"):""}`;
}
async function refreshHealth(){
  if(state.healthLoading)return;
  state.healthLoading=true;
  const controller=new AbortController(), timeout=setTimeout(()=>controller.abort(),8000), node=$("delivery-status");
  try{
    const response=await fetch("/api/health",{cache:"no-store",signal:controller.signal});
    if(!response.ok)throw new Error("status unavailable");
    const data=await response.json(), status=data.forwarding || {};
    node.querySelector("span").textContent=deliveryMessage(data);
    node.classList.toggle("error",!data.available || ["paused","unknown","unavailable"].includes(status.state));
    node.classList.toggle("waiting",["waiting","queued"].includes(status.state));
    const sources=Array.isArray(data.sources)?data.sources:[];
    node.title="服务商报告成功不代表已阅读，也不能保证内容未被过滤或图片正常显示。"+sources.map(source=>`${sourceLabel(source.source)}最近采集成功：${source.last_success?displayDate(source.last_success,true):"暂无记录"}`).join("；");
  }catch(_){node.querySelector("span").textContent="微信：状态未确认";node.classList.add("error");node.classList.remove("waiting");node.title="暂时无法核对本机发送回执；归档内容仍可阅读。";}
  finally{clearTimeout(timeout);state.healthLoading=false;}
}
async function refresh(manual=false){
  if(state.loading)return;
  state.loading=true;if(manual)$("refresh").classList.add("busy");
  setSync("正在检查更新");
  const controller=new AbortController();
  const timeout=setTimeout(()=>controller.abort(),8000);
  try{
    const response=await fetch("/api/entries",{cache:"no-store",signal:controller.signal});
    const data=await response.json();
    if(!response.ok || !Array.isArray(data.entries))throw new Error(data.error || "读取归档失败");
    if(state.version!==data.version){
      const old=new Map(state.entries.map(entry=>[entry.key,entry]));
      if(state.loaded)for(const entry of data.entries){const before=old.get(entry.key);if(!before)state.changes.set(entry.key,"new");else if(before.version!==entry.version)state.changes.set(entry.key,"updated");}
      const previousSelected=selectedEntry();state.entries=data.entries;state.version=data.version;
      for(const key of state.changes.keys())if(!state.entries.some(entry=>entry.key===key))state.changes.delete(key);
      const visible=filteredEntries();if(!visible.some(entry=>entry.key===state.selected))state.selected=visible[0]?.key || null;
      updateNavigation();renderList(true);renderReader(Boolean(previousSelected && previousSelected.key===state.selected));
      state.loaded=true;
    }
    setSync("归档已同步");
  }catch(error){setSync("同步未完成",true);if(!state.loaded){$("entry-list").replaceChildren();const empty=element("div","list-empty");empty.append(element("span","empty-symbol","—"),element("p","",controller.signal.aborted?"本机归档读取超时，稍后自动重试。":error.message),element("small","","窗口会自动重试，无需刷新页面。"));$("entry-list").append(empty);}}
  finally{clearTimeout(timeout);state.loading=false;$("refresh").classList.remove("busy");}
}
document.querySelectorAll("[data-source]").forEach(button=>button.addEventListener("click",()=>{state.source=button.dataset.source;state.changesOnly=false;applyFilters();}));
$("changes-filter").addEventListener("click",()=>{state.changesOnly=!state.changesOnly;if(state.changesOnly)state.source="all";applyFilters();});
$("change-toast").querySelector("button").addEventListener("click",()=>{state.changesOnly=true;state.source="all";applyFilters();});
let searchTimer;$("search").addEventListener("input",event=>{clearTimeout(searchTimer);searchTimer=setTimeout(()=>{state.search=event.target.value.trim();applyFilters();},100);});
$("sort").addEventListener("change",event=>{state.sort=event.target.value;applyFilters();});
$("date").addEventListener("change",event=>{state.date=event.target.value;applyFilters();});
$("compact-date").addEventListener("change",event=>{state.date=event.target.value;applyFilters();});
$("clear-date").addEventListener("click",()=>{state.date="";$("date").value="";applyFilters();});
$("clear-compact-date").addEventListener("click",()=>{state.date="";applyFilters();});
$("refresh").addEventListener("click",()=>{refresh(true);refreshHealth();});
$("back-to-list").addEventListener("click",()=>document.body.classList.remove("mobile-reading"));
$("close-image").addEventListener("click",()=>$("image-dialog").close());
$("previous-image").addEventListener("click",()=>{if(state.imageIndex>0){state.imageIndex--;updateLightbox();}});
$("next-image").addEventListener("click",()=>{if(state.imageIndex<state.gallery.length-1){state.imageIndex++;updateLightbox();}});
$("image-dialog").addEventListener("click",event=>{if(event.target===$("image-dialog"))$("image-dialog").close();});
$("image-dialog").addEventListener("keydown",event=>{if(event.key==="ArrowLeft"&&state.imageIndex>0){state.imageIndex--;updateLightbox();}if(event.key==="ArrowRight"&&state.imageIndex<state.gallery.length-1){state.imageIndex++;updateLightbox();}});
document.addEventListener("visibilitychange",()=>{if(!document.hidden){refresh();refreshHealth();}});
refresh();refreshHealth();setInterval(()=>{if(!document.hidden){refresh();refreshHealth();}},5000);
