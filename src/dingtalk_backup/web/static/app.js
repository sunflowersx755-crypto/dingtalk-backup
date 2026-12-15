"use strict";
const $ = id => document.getElementById(id);
const node = (tag, text) => {
  const el = document.createElement(tag);
  if (text != null) el.textContent = text;
  return el;
};
let current = "", conversations = [], version = 0, searchVersion = 0, timer;
const flow = $("flow"), messages = $("messages");

async function get(path, params = {}) {
  const response = await fetch("/api/" + path + "?" + new URLSearchParams(params));
  if (!response.ok) throw Error("读取失败");
  return response.json();
}
function failed() {
  $("notice").textContent = "读取失败，请检查本机服务后重试";
}
function highlight(el, text, spans = []) {
  const chars = Array.from(text);
  let pos = 0;
  for (const [start, end] of spans) {
    el.append(chars.slice(pos, start).join(""), node("mark", chars.slice(start, end).join("")));
    pos = end;
  }
  el.append(chars.slice(pos).join(""));
}
function message(item, hit) {
  const el = node("article");
  el.dataset.id = item.id;
  if (item.is_self) el.classList.add("mine");
  if (hit) el.classList.add("target");
  const render = (tag, key, text, prefix = "") => {
    const child = node(tag, prefix);
    highlight(child, text, hit?.highlights.find(h => h.location === key)?.matches);
    return child;
  };
  const label = render("small", "sender", item.sender_name || (item.is_self ? "我" : "未知发送者"));
  label.append("    " + item.tm);
  const body = node("div");
  if (item.quote_text) body.append(render("p", "quote", item.quote_text, "引用 · "));
  highlight(body, item.clean_text, hit?.highlights.find(h => h.location === "body")?.matches);
  if (item.forward_text) body.append(render("p", "forward", item.forward_text, "转发 · "));
  if (item.attachments.length || item.reactions.length) body.append(node("br"));
  for (const file of item.attachments) {
    body.append(render("span", "file", file.file_name || file.media_kind, "附件 · "));
  }
  for (const reaction of item.reactions) {
    const badge = node("span", reaction.emoji + " " + reaction.count);
    badge.title = reaction.users.join("、");
    body.append(badge);
  }
  el.append(label, body);
  return el;
}
async function load(params = {}, hit = null) {
  const ticket = ++version;
  const paging = params.before || params.after;
  if (!paging) messages.replaceChildren();
  $("older").disabled = $("newer").disabled = true;
  $("notice").textContent = "正在读取…";
  try {
    const {items} = await get("messages", {cid: current, ...params});
    if (ticket !== version) return;
    const nodes = items.map(m => message(m, hit?.id === m.id ? hit : null));
    const height = flow.scrollHeight;
    if (params.before) messages.prepend(...nodes);
    else messages.append(...nodes);
    if (!params.after) $("older").hidden = !items.length;
    if (!params.before) $("newer").hidden = !items.length || (!paging && !hit && !params.day);
    if (params.before) flow.scrollTop += flow.scrollHeight - height;
    else if (hit) messages.querySelector(".target")?.scrollIntoView({block: "center"});
    else if (!paging) flow.scrollTop = params.day ? 0 : flow.scrollHeight;
    $("notice").textContent = items.length ? "" : paging ? "已到边界" : "此处暂无消息";
  } finally {
    if (ticket === version) $("older").disabled = $("newer").disabled = false;
  }
}
function select(row, hit = null) {
  current = row.cid;
  document.body.classList.add("reading");
  $("title").textContent = row.title || row.cid;
  $("dates").replaceChildren(new Option("最新消息", ""));
  for (const b of $("list").children) b.classList.toggle("active", b.dataset.cid === current);
  get("conversation/days", {cid: current}).then(({days}) => {
    if (current === row.cid) {
      for (const day of days.reverse()) $("dates").add(new Option(day, day));
    }
  }).catch(failed);
  load(hit ? {around: hit.id} : {}, hit).catch(failed);
}
function show(rows, searching = false, append = false) {
  const list = $("list");
  if (!append) list.replaceChildren();
  $("caption").textContent = searching ? "搜索结果" : "会话";
  for (const row of rows) {
    const button = node("button");
    button.dataset.cid = row.cid;
    if (row.cid === current && !searching) button.className = "active";
    button.append(node("small", row.tm?.slice(0, 10)), node("b", row.title || row.cid));
    const preview = node("span");
    const fragment = row.highlights?.[0]?.fragments[0];
    if (fragment) highlight(preview, fragment.text, fragment.matches);
    else preview.textContent = row.preview || row.clean_text || "暂无消息";
    button.append(preview);
    button.onclick = () => select(row, searching ? row : null);
    list.append(button);
  }
  const count = list.children.length;
  $("count").textContent = count + " 条";
  if (!count) list.append(node("p", searching ? "没有匹配的消息" : "暂无会话"));
  if (searching && rows.length === 50) {
    const more = node("button", "更多结果");
    more.onclick = () => { more.remove(); search(count); };
    list.append(more);
  }
}
function search(offset = 0) {
  const q = $("query").value.trim(), ticket = ++searchVersion;
  $("filter").hidden = Boolean(q);
  if (!q) {
    const filter = $("filter").value.trim().toLowerCase();
    show(conversations.filter(c => (c.title + " " + c.cid).toLowerCase().includes(filter)));
    return;
  }
  get("search", {q, offset}).then(({items}) => {
    if (ticket === searchVersion) show(items, true, offset > 0);
  }).catch(failed);
}

$("back").onclick = () => document.body.classList.remove("reading");
$("older").onclick = () => {
  if (!messages.firstChild) return;
  return load({before: messages.firstChild.dataset.id}).catch(failed);
};
$("newer").onclick = () => {
  if (!messages.lastChild) return;
  return load({after: messages.lastChild.dataset.id}).catch(failed);
};
$("dates").onchange = e => load(e.target.value ? {day: e.target.value} : {}).catch(failed);
$("query").oninput = () => {
  $("back").click();
  clearTimeout(timer);
  ++searchVersion;
  timer = setTimeout(search, 180);
};
$("filter").oninput = () => search();
document.addEventListener("keydown", e => {
  if (e.key === "/" && !e.ctrlKey && !e.metaKey && !e.altKey && !$("modal").open &&
      !["INPUT", "SELECT"].includes(e.target.tagName)) {
    e.preventDefault();
    $("query").focus();
    $("query").select();
  }
});
$("theme").onclick = () => document.documentElement.classList.toggle("dark");
$("close").onclick = () => $("modal").close();
$("status").onclick = () => get("status").then(stats => {
  const labels = {messages:"消息", conversations:"会话", contacts:"联系人", attachments:"附件记录",
                  sync_gaps:"同步缺口", cross_floor:"跨会话起点", cross_scan:"跨会话终点"};
  $("details").replaceChildren();
  for (const [key, label] of Object.entries(labels)) {
    let value = stats[key];
    if (key.startsWith("cross_") && value != null)
      value = new Date((value + 28800) * 1000).toISOString().slice(0, 19).replace("T", " ");
    $("details").append(node("dt", label), node("dd", value ?? "—"));
  }
  $("modal").showModal();
}).catch(failed);
get("conversations").then(({items}) => {
  conversations = items;
  search();
  if (items.length && !matchMedia("(max-width:700px)").matches) select(items[0]);
  if (!items.length) $("notice").textContent = "请先在终端同步消息";
}).catch(failed);
