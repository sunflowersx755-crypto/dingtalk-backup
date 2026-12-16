"use strict";
const $ = id => document.getElementById(id);
const token = document.querySelector('meta[name="ddb-token"]').content;
const state = {all: [], cid: null, kind: "all", rows: [], version: 0, listVersion: 0,
  busy: false, older: false, newer: false, searchVersion: 0, searchArgs: null, offset: 0, scrollLockUntil: 0};
const stream = $("timeline");
function el(tag, value, cls) {
  const node = document.createElement(tag);
  if (value != null) node.textContent = value;
  if (cls) node.className = cls;
  return node;
}
function notice(text) {
  $("notice").textContent = text;
  clearTimeout(notice.timer);
  notice.timer = setTimeout(() => $("notice").replaceChildren(), 5500);
}
function action(fn) {
  return async event => { try { await fn(event); } catch (e) { notice(e.message); } };
}
function button(text, fn, cls) {
  const node = el("button", text, cls);
  node.onclick = action(fn);
  return node;
}
function option(label, value) { return new Option(label, value); }
async function api(path, params = {}, method = "GET", body) {
  const url = new URL(path, location.origin);
  url.search = new URLSearchParams(params);
  const headers = method === "GET" ? {} : {"X-DDB-Token": token};
  if (body) headers["Content-Type"] = "application/json";
  const res = await fetch(url, {method, headers, body: body && JSON.stringify(body)});
  const data = await res.json();
  if (!res.ok) throw Error(typeof data.detail === "string" ? data.detail : "请求失败（" + res.status + "）");
  return data;
}
const active = () => state.all.find(c => c.cid === state.cid);
// All paths are fixed artwork. Archived values only enter text nodes or validated URLs.
const paths = {
  chats: "M4 3.5h12a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H9l-5 4v-4a2 2 0 0 1-2-2v-8a2 2 0 0 1 2-2ZM7 8h6m-6 3h4m10-2v9a2 2 0 0 1-2 2h-3v2l-4-2",
  archive: "M3 4h18v5H3zM5 9v11h14V9m-9 4h4",
  search: "M19 19l-5-5m2-5a7 7 0 1 1-14 0 7 7 0 0 1 14 0Z",
  pin: "m8 3 10 4-3 3-1 5-9-4 4-3zM9 13l-4 8",
  mute: "M5 10H2v5h4l5 4V6L6 10m10-1 6 6m0-6-6 6",
  edit: "m4 16-1 5 5-1L20 8l-4-4Zm10-10 4 4",
  calendar: "M3 6h18v15H3zM7 3v6m10-6v6M3 11h18m-13 4h2m3 0h2",
  filter: "M3 6h4m4 0h10M7 3v6M3 17h11m4 0h3m-7-3v6",
  sun: "M16 12a4 4 0 1 1-8 0 4 4 0 0 1 8 0ZM12 2v2m0 16v2M2 12h2m16 0h2M5 5l2 2m10 10 2 2M5 19l2-2M17 7l2-2",
  moon: "M20 15A8.5 8.5 0 0 1 9 4a9 9 0 1 0 11 11Z",
  system: "M3 4h18v13H3zM12 17v4m-4 0h8",
  link: "m9 15 6-6m-4-2 2-2a4 4 0 0 1 6 6l-3 3m-3 3-2 2a4 4 0 0 1-6-6l3-3",
  quote: "M4 6h6v6l-4 5H4l3-5H4zM14 6h6v6l-4 5h-2l3-5h-3z",
  copy: "M8 8h12v13H8zM5 16H3V3h12v2",
  download: "M12 3v12m-5-5 5 5 5-5M4 16v5h16v-5",
  zoom: "M16 10a6 6 0 1 1-12 0 6 6 0 0 1 12 0Zm-9 0h6m-3-3v6m5 2 6 6",
  close: "M6 6l12 12M18 6 6 18", external: "M12 4h8v8m0-8L10 14m-2-9H4v15h15v-4",
  forward: "M4 19c0-7 4-12 11-12V3l6 6-6 6v-4c-5 0-9 3-11 8Z",
  file: "M5 2h9l5 5v15H5zM14 2v6h5",
  sheet: "M7 11h10v8H7zM7 15h10m-6-4v8",
  pdf: "M7 17c4-4 5-9 4-8-2 2 2 9 6 7 1-2-6-1-10 1Z",
  doc: "M8 12h8m-8 4h6", slides: "M7 11h10v6H7zM12 17v3",
  zip: "M10 4h2m-2 3h2m-2 3h2m-2 3h2m-2 3h3v3h-3z",
  audio: "M10 17V9l6-1v7m-6 2a2 2 0 1 1-2-2h2m6 0a2 2 0 1 1-2-2h2",
  video: "m9 11 6 4-6 4z", image: "m7 18 3-5 2 3 2-2 3 4zm2-7h.1",
  down: "M12 3v17m-6-6 6 6 6-6", check: "m4 12 5 5 11-12",
  menu: "M3 5h18M3 12h18M3 19h18", clock: "M21 12a9 9 0 1 1-18 0 9 9 0 0 1 18 0Zm-9-5v5l4 2"
};
function icon(name, file = false) {
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  for (const [key, value] of Object.entries({viewBox:"0 0 24 24", fill:"none", stroke:"currentColor",
    "stroke-width":"1.6", "stroke-linecap":"round", "stroke-linejoin":"round", "aria-hidden":"true", focusable:"false"})) {
    svg.setAttribute(key, value);
  }
  const path = document.createElementNS("http://www.w3.org/2000/svg", "path");
  path.setAttribute("d", (file && name !== "file" ? paths.file + " " : "") + paths[name]);
  svg.append(path);
  return svg;
}
for (const slot of document.querySelectorAll("[data-icon]")) slot.append(icon(slot.dataset.icon));
function label(control, glyph, name, compact = false) {
  control.replaceChildren(icon(glyph), el("span", name, compact ? "sr-only" : ""));
  control.title = name;
}
function avatar(name, key, group = false) {
  let hash = 0;
  for (const char of String(key || name)) hash = (hash * 31 + char.codePointAt(0)) | 0;
  const node = el("span", Array.from((name || "佚").trim())[0] || "佚",
    "avatar tone-" + (hash & 7) + (group ? " group" : ""));
  node.setAttribute("aria-hidden", "true");
  return node;
}
const compactCount = n => n >= 10000 ? (n / 10000).toFixed(1).replace(/\.0$/, "") + "万" : String(n);
const shanghaiDay = new Intl.DateTimeFormat("sv-SE", {timeZone:"Asia/Shanghai"});
function shortDate(tm) {
  if (!tm) return "";
  const today = shanghaiDay.format(new Date());
  if (tm.slice(0,10) === today) return tm.slice(11,16);
  return tm.slice(0,4) === today.slice(0,4) ? tm.slice(5,10) : tm.slice(0,10);
}
function header() {
  const c = active();
  $("title").textContent = c?.display_title || "选择会话";
  $("stats").textContent = c ? (c.kind === "group" ? "群聊" : c.kind === "direct" ? "单聊" : "会话") +
    " · " + c.message_count.toLocaleString() + " 条消息 · 本人 " + c.my_message_count.toLocaleString() + " 条 · " + c.date_count + " 个活跃日" : "";
  label($("pin"), "pin", c?.is_pinned ? "取消置顶" : "置顶");
  label($("noisy"), "mute", c?.is_noisy ? "取消降噪" : "降噪");
  for (const id of ["pin","noisy","alias","latest","day","days","self","media"]) $(id).disabled = !c;
}
function nav() {
  const term = $("conversation-q").value.trim().toLocaleLowerCase();
  const rows = state.all.filter(c => (state.kind === "all" || state.kind === c.kind ||
    (state.kind === "pinned" && c.is_pinned)) && ($("include-noisy").checked || !c.is_noisy) &&
    [c.display_title,c.title].some(s => (s || "").toLocaleLowerCase().includes(term)));
  $("conversation-count").textContent = rows.length;
  const conversations = $("conversations");
  const active = document.activeElement;
  const focusedCid = conversations.contains(active) ? active.dataset.cid : undefined;
  const cards = rows.map(c => {
    const n = button("", () => select(c.cid), "card");
    n.dataset.cid = c.cid;
    n.setAttribute("aria-current", String(c.cid === state.cid));
    const body = el("span", null, "card-body"), top = el("span", null, "card-line");
    if (c.is_pinned) top.append(icon("pin"));
    const when = el("time", shortDate(c.last_time));
    when.title = c.last_time || "";
    top.append(el("strong", c.display_title), when);
    const bottom = el("span", null, "card-line preview");
    bottom.append(el("span", c.last_preview || "暂无预览", "excerpt"), el("span", compactCount(c.message_count), "count"),
      el("span", "我 " + compactCount(c.my_message_count), "count"));
    if (c.is_noisy) { const mute = el("span"); mute.title = "已降噪"; mute.append(icon("mute")); bottom.append(mute); }
    body.append(top, bottom);
    n.append(avatar(c.display_title, c.cid, c.kind === "group"), body);
    return n;
  });
  conversations.replaceChildren(...cards);
  cards.find(card => card.dataset.cid === focusedCid)?.focus({preventScroll:true});
  if (!rows.length) $("conversations").append(el("p","没有匹配的会话。试试其他名称或切换分类。","empty"));
}
async function list() {
  const v = ++state.listVersion;
  const all = await api("/api/conversations");
  if (v === state.listVersion) { state.all = all; nav(); header(); }
}
async function patch(fields) {
  if (!state.cid) return;
  await api("/api/conversation", {}, "PATCH", {cid:state.cid,...fields});
  await list();
}
function deepLink(cid, target = {}) {
  const url = new URL("/", location.origin);
  url.search = new URLSearchParams({cid,...target});
  return url;
}
function modal(title, content, lightbox = false) {
  $("modal-title").textContent = title;
  $("modal-body").replaceChildren(content);
  $("modal").classList.toggle("lightbox",lightbox);
  if (!$("modal").open) $("modal").showModal();
}
function linked(text) {
  const frag = document.createDocumentFragment();
  const tokens = /https?:\/\/[^\s<>"，。！？；、【】]+|(?:(?<![\w.+\-@])|(?<![.@])(?=@\p{Script=Han}))@([\p{L}\p{N}_·-]+)(?![\p{L}\p{N}_·-]|\.[a-z0-9-])(?:[(（]([^()\n（）]+)[)）])?/giu;
  let start = 0;
  for (const match of text.matchAll(tokens)) {
    frag.append(document.createTextNode(text.slice(start, match.index)));
    const raw = match[0];
    if (match[1]) {
      const mention = el("span", match[2] === match[1] ? "@" + match[1] : raw,
        "mention" + (match[1] === "所有人" ? " everyone" : ""));
      mention.title = raw;
      frag.append(mention);
    } else {
      const openers = {")":"(", "]":"[", "}":"{", "）":"（", "】":"【", "》":"《"};
      let href = raw;
      while (href) {
        const last = href.at(-1), opener = openers[last];
        if (!".,;:!?，。；：！？”’".includes(last) &&
            !(opener && href.split(last).length > href.split(opener).length)) break;
        href = href.slice(0, -1);
      }
      let url;
      try { url = new URL(href); } catch { /* Keep malformed URLs readable. */ }
      if (url && ["http:", "https:"].includes(url.protocol)) {
        const long = href.length > 56;
        const a = el("a", long ? url.host + url.pathname.slice(0,24) + "…" : href);
        a.href = href;
        a.title = href;
        a.rel = "noopener noreferrer";
        a.target = "_blank";
        if (long) a.append(icon("external"));
        frag.append(a);
        if (href !== raw) frag.append(document.createTextNode(raw.slice(href.length)));
      } else frag.append(document.createTextNode(raw));
    }
    start = match.index + raw.length;
  }
  frag.append(document.createTextNode(text.slice(start)));
  return frag;
}
function copyButton(glyph, name, getText, compact = true) {
  const b = button("", async () => {
    await navigator.clipboard.writeText(getText());
    clearTimeout(b.resetTimer);
    label(b, "check", "已复制", compact);
    notice("已复制");
    b.resetTimer = setTimeout(() => label(b, glyph, name, compact), 1500);
  });
  label(b, glyph, name, compact);
  return b;
}
function prose(text) {
  const body = el("div", null, "prose");
  let start = 0;
  for (const match of text.matchAll(/```(?:([a-z0-9_+#.-]+)?[ \t]*\r?\n)?([\s\S]*?)```/gi)) {
    body.append(linked(text.slice(start, match.index)));
    const box = el("div", null, "code-block"), pre = el("pre");
    const bar = el("div", null, "code-bar");
    bar.append(el("span", match[1] || "代码"), copyButton("copy", "复制代码", () => match[2], false));
    pre.append(el("code", match[2]));
    box.append(bar, pre);
    body.append(box);
    start = match.index + match[0].length;
  }
  body.append(linked(text.slice(start)));
  return body;
}
function formatBytes(bytes) {
  if (bytes == null || !Number.isFinite(bytes) || bytes < 0) return "";
  const units = ["B","KB","MB","GB","TB"];
  let value = bytes, unit = 0;
  while (value >= 1024 && unit < units.length - 1) { value /= 1024; unit++; }
  return value.toLocaleString("en-US", {maximumFractionDigits:unit ? 1 : 0}) + " " + units[unit];
}
function fileType(a) {
  const ext = (a.file_name || "").split(".").pop().toLowerCase();
  for (const [type, extensions] of Object.entries({
    sheet:["xlsx","xls","csv"], pdf:["pdf"], doc:["docx","doc","txt"], slides:["pptx","ppt"],
    zip:["zip","7z","rar","gz"], image:["png","jpg","jpeg","webp","gif"], audio:["mp3","wav","m4a","ogg"],
    video:["mp4","mov","webm","mkv"]
  })) if (extensions.includes(ext)) return type;
  return ["audio","video","image"].includes(a.media_kind) ? a.media_kind : "file";
}
function downloadLink(url, name = "安全下载") {
  const a = el("a", null, "download");
  a.append(icon("download"), document.createTextNode(name));
  a.href = url + "?download=1";
  return a;
}
function mediaCard(a) {
  const downloaded = a.status === "downloaded", name = a.file_name || a.media_kind || "附件";
  const n = el("div", null, "file" + (downloaded ? "" : " pending-file"));
  const url = "/api/attachments/" + encodeURIComponent(a.id) + "/file";
  const size = formatBytes(a.size_bytes), type = fileType(a);
  const info = el("div", null, "file-info"), badge = el("span", null, "file-icon " + type);
  badge.append(icon(type, true));
  const summary = el("div");
  const labels = {downloaded:"已下载",pending:"待下载",failed:"下载失败",expired:"资源已过期",no_permission:"无访问权限"};
  summary.append(el("strong", name), el("small", [size, labels[a.status] || a.status].filter(Boolean).join(" · ")));
  info.append(badge, summary);
  n.append(info);
  if (downloaded) {
    if (a.can_inline) {
      const zoom = button("", () => {
        const preview = el("div", null, "image-stage"), full = el("img");
        full.src = url; full.alt = name;
        const caption = el("div", null, "image-caption");
        caption.append(el("span", size || "大小未知"), downloadLink(url, "安全下载原图"));
        preview.append(full, caption);
        modal(name, preview, true);
      }, "thumbnail skeleton");
      zoom.setAttribute("aria-label", "放大预览 " + name);
      const img = el("img");
      img.alt = name; img.loading = "lazy";
      img.onload = () => zoom.classList.remove("skeleton");
      img.onerror = () => { zoom.classList.remove("skeleton"); zoom.replaceChildren(el("span", "预览不可用")); zoom.disabled = true; };
      img.src = url;
      zoom.append(img, icon("zoom"));
      n.append(zoom);
    }
    n.append(downloadLink(url));
  } else {
    if (a.error_msg) n.append(el("small", a.error_msg));
    if (["pending","failed"].includes(a.status)) {
      const fetchButton = button("", async () => {
        fetchButton.disabled = true;
        fetchButton.setAttribute("aria-busy", "true");
        label(fetchButton, "clock", "正在拉取…");
        try {
          const updated = await api("/api/attachments/" + encodeURIComponent(a.id) + "/fetch", {}, "POST");
          n.replaceWith(mediaCard(updated));
        } finally {
          fetchButton.disabled = false;
          fetchButton.removeAttribute("aria-busy");
          label(fetchButton, "download", "从钉钉拉取到本地");
        }
      });
      label(fetchButton, "download", "从钉钉拉取到本地");
      n.append(fetchButton);
    }
  }
  return n;
}
function messageLink(m) {
  const url = deepLink(m.cid, {mid:m.mid});
  history.replaceState(null, "", url);
  return url.href;
}
function timestamp(tm, short = false) {
  const time = el("time", short ? (tm.match(/\d{2}:\d{2}:\d{2}/)?.[0] || tm) : tm);
  time.title = tm;
  return time;
}
function centeredTop(node) {
  const box = node.getBoundingClientRect(), view = stream.getBoundingClientRect();
  const offset = box.height + 56 > stream.clientHeight ? 44 : (stream.clientHeight - box.height) / 2;
  return Math.max(0, stream.scrollTop + box.top - view.top - offset);
}
function focusMessage(node, instant = false) {
  const top = centeredTop(node);
  if (instant || matchMedia("(prefers-reduced-motion: reduce)").matches) {
    const v = state.version;
    state.scrollLockUntil = performance.now() + 220;
    stream.scrollTop = top;
    requestAnimationFrame(() => {
      if (v !== state.version || !node.isConnected) return;
      state.scrollLockUntil = performance.now() + 180;
      stream.scrollTop = centeredTop(node);
    });
  } else {
    state.scrollLockUntil = performance.now() + 700;
    stream.scrollTo({top, behavior: "smooth"});
  }
  node.classList.remove("pulse");
  void node.offsetWidth;
  node.classList.add("pulse");
}
function quoteCard(q, cid) {
  const locate = () => {
    const row = state.rows.find(r => r.mid === q.mid);
    if (row) {
      history.replaceState(null, "", deepLink(cid, {mid:q.mid}));
      focusMessage($("msg-" + row.id));
    } else return select(cid, {around_mid:q.mid});
  };
  const card = q.mid ? button("", locate, "quote") : el("div", null, "quote");
  const head = el("span", null, "quote-head");
  head.append(icon("quote"), el("strong", q.sender || "引用消息"), timestamp(q.tm));
  card.append(head, el("span", q.text, "quote-preview"));
  if (q.mid) {
    card.title = "点击定位原消息";
    card.append(el("span", "点击定位原消息", "locate"));
  }
  return card;
}
function forwardCard(rows) {
  const card = el("div", null, "forward");
  const name = "合并转发的聊天记录（" + rows.length + " 条）";
  const head = el("strong"); head.append(icon("forward"), document.createTextNode(name));
  card.append(head);
  for (const row of rows.slice(0,3)) {
    const line = el("div", null, "forward-preview");
    line.append(el("b", (row.sender || "未知发送者") + "："), document.createTextNode(row.text));
    card.append(line);
  }
  card.append(button("展开全部记录", () => {
    const timeline = el("ol", null, "forward-list");
    for (const row of rows) {
      const item = el("li"), detail = el("div"), meta = el("div", null, "meta");
      meta.append(el("strong", row.sender || "未知发送者"), timestamp(row.tm));
      detail.append(meta, prose(row.text));
      item.append(avatar(row.sender, row.sender), detail);
      timeline.append(item);
    }
    modal(name, timeline);
  }));
  return card;
}
function grouped(prev, m) {
  const sender = m.sender_id || m.sender_name;
  const delta = m.ts_ms - prev?.ts_ms;
  return Boolean(prev && sender && sender === (prev.sender_id || prev.sender_name) &&
    m.is_self === prev.is_self && m.day === prev.day && delta >= 0 && delta <= 180000);
}
function message(m, joined) {
  const name = m.sender_name || m.sender_id || "未知发送者";
  const node = el("article", null, "message" + (m.is_self ? " mine" : "") + (joined ? " joined" : ""));
  node.id = "msg-" + m.id;
  node.setAttribute("aria-label", name + " " + m.tm);
  const col = el("div", null, "msg-col"), meta = el("div", null, "meta");
  meta.append(el("strong", name), timestamp(m.tm,true));
  const wrap = el("div", null, "bubble-wrap"), bubble = el("div", null, "bubble");
  bubble.tabIndex = -1; // A tap on plain message text can reveal its actions.
  if (m.quote) bubble.append(quoteCard(m.quote, m.cid));
  if (m.clean_text) bubble.append(prose(m.clean_text));
  if (m.forwards.length) bubble.append(forwardCard(m.forwards));
  for (const a of m.attachments) bubble.append(mediaCard(a));
  const tools = el("div", null, "message-tools");
  tools.setAttribute("role", "group"); tools.setAttribute("aria-label", "消息操作");
  tools.append(timestamp(m.tm, true), copyButton("link", "复制消息链接", () => messageLink(m)));
  wrap.append(bubble, tools);
  col.append(meta, wrap);
  if (m.reactions.length) {
    const reactions = el("div", null, "reactions");
    for (const r of m.reactions) {
      const pill = el("span", null, "reaction");
      pill.append(el("b", r.emoji), el("span", r.count));
      pill.title = r.users.join("、"); reactions.append(pill);
    }
    col.append(reactions);
  }
  node.append(avatar(name, m.sender_id || name), col);
  return node;
}
const weekday = new Intl.DateTimeFormat("zh-CN", {timeZone:"Asia/Shanghai", weekday:"long"});
function block(rows, previous) {
  const part = document.createDocumentFragment();
  for (const row of rows) {
    if (previous?.day !== row.day) {
      const date = new Date(row.day + "T00:00:00+08:00");
      const [year, month, day] = row.day.split("-");
      const text = Number.isNaN(date.getTime()) ? row.day : year + "年" + month + "月" + day + "日 " + weekday.format(date);
      part.append(el("div", text, "date"));
    }
    part.append(message(row, grouped(previous, row)));
    previous = row;
  }
  return part;
}
function skeleton() {
  const box = el("div", null, "loading");
  box.setAttribute("role", "status"); box.setAttribute("aria-label", "正在读取聊天记录");
  for (let i = 0; i < 5; i++) box.append(el("div", null, "skeleton"));
  return box;
}
function paging() {
  $("older").hidden = !state.older; $("newer").hidden = !state.newer;
  $("latest").hidden = !state.newer;
  $("older").disabled = $("newer").disabled = state.busy;
}
async function select(cid, anchor = {}) {
  if (!cid) return;
  const v = ++state.version;
  endAlias();
  // A quote may refer to an unarchived message. Keep the current page until it resolves.
  const keepPage = cid === state.cid && anchor.around_mid && state.rows.length > 0;
  state.cid = cid; state.busy = true;
  if (!keepPage) {
    state.rows = []; state.older = state.newer = false;
    $("messages").replaceChildren(skeleton());
  }
  const changed = $("days").dataset.cid !== cid;
  if (changed) { $("days").replaceChildren(option("活跃日期","")); delete $("days").dataset.cid; }
  document.body.classList.remove("nav-open");
  nav(); header(); paging();
  try {
    const [page,days] = await Promise.all([
      api("/api/messages",{cid,...anchor,only_self:+$("self").checked,has_media:+$("media").checked}),
      changed ? api("/api/conversation/days",{cid}) : null
    ]);
    if (v !== state.version) return;
    if (days) {
      $("days").replaceChildren(option("活跃日期",""),...days.days.map(d => option(d.day+" · "+d.count+" 条",d.day)));
      $("days").dataset.cid = cid;
    }
    $("day").value = anchor.around_day || ""; $("days").value = $("day").value;
    const target = anchor.around_mid ? {mid:anchor.around_mid} : anchor.around_day ? {day:anchor.around_day} : {};
    history.replaceState(null,"",deepLink(cid,target));
    if (page.filter_bypassed) { $("self").checked = $("media").checked = false; notice("已展开原消息所在的完整上下文"); }
    state.rows = page.items; state.older = page.has_older; state.newer = page.has_newer;
    $("messages").replaceChildren(block(page.items));
    if (!page.items.length) $("messages").append(el("p","当前范围没有消息。可调整上方筛选条件或选择其他会话。","empty"));
    paging();
    const focus = $("msg-"+page.anchor_id);
    if (focus) focusMessage(focus, true);
    else {
      state.scrollLockUntil = performance.now() + 180;
      stream.scrollTop = stream.scrollHeight;
    }
  } catch (e) {
    if (v !== state.version) return;
    if (keepPage) notice(e.message);
    else $("messages").replaceChildren(el("p",e.message,"empty"));
  }
  finally { if (v === state.version) { state.busy = false; paging(); } }
}
async function extend(older) {
  if (state.busy || !(older ? state.older : state.newer)) return;
  const v = state.version;
  const edge = older ? state.rows[0] : state.rows.at(-1);
  const prefix = older ? "before_" : "after_";
  state.busy = true; paging();
  try {
    const page = await api("/api/messages",{cid:state.cid,[prefix+"ts_ms"]:edge.ts_ms,[prefix+"id"]:edge.id,
      only_self:+$("self").checked,has_media:+$("media").checked});
    if (v !== state.version) return;
    if (older) {
      const first = $("msg-"+edge.id), bubble = first.querySelector(".bubble");
      const top = bubble.getBoundingClientRect().top;
      if (page.items.length && page.items.at(-1).day === edge.day) {
        $("messages").firstElementChild.remove();
        first.classList.toggle("joined", grouped(page.items.at(-1), edge));
      }
      $("messages").prepend(block(page.items)); state.rows.unshift(...page.items); state.older = page.has_older;
      paging(); stream.scrollTop += bubble.getBoundingClientRect().top - top;
    } else {
      $("messages").append(block(page.items,edge)); state.rows.push(...page.items); state.newer = page.has_newer;
    }
  } finally { if (v === state.version) { state.busy = false; paging(); } }
}
function highlight(hit) {
  const p = el("p"); const frag = hit.highlight.fragments[0];
  if (!frag) { p.textContent = hit.clean_text.slice(0,140); return p; }
  // Python indices count Unicode code points; JS string offsets count UTF-16 units.
  const chars = Array.from(frag.text); let pos = 0;
  for (const [a,b] of frag.matches) {
    p.append(document.createTextNode(chars.slice(pos,a).join("")),el("mark",chars.slice(a,b).join("")));
    pos = b;
  }
  p.append(document.createTextNode(chars.slice(pos).join(""))); return p;
}
function drawer(open) {
  const panel = $("drawer");
  if (panel.hidden !== !open) {
    const streamTop = stream.getBoundingClientRect().top;
    const anchor = Array.from($("messages").querySelectorAll(".message"))
      .find(message => message.getBoundingClientRect().bottom > streamTop + 36);
    const before = anchor ? anchor.getBoundingClientRect().top - streamTop : 0;
    panel.hidden = !open;
    if (anchor) {
      state.scrollLockUntil = performance.now() + 180;
      stream.scrollTop += anchor.getBoundingClientRect().top - stream.getBoundingClientRect().top - before;
    }
  }
  $("toggle-search").setAttribute("aria-expanded",String(open));
  if (open) {
    $("query").focus();
    $("query").select();
  } else $("toggle-search").focus();
}
function filterCount() {
  const form = $("search-form");
  $("filter-count").textContent = form.querySelectorAll("input:checked").length +
    ["sender","start","end"].filter(id => $(id).value).length;
}
async function search(more) {
  if (!more) {
    const args = {q:$("query").value,exact:+$("exact").checked,exclude_noisy:+$("exclude").checked,
      only_self:+$("search-self").checked,has_media:+$("search-media").checked};
    if ($("current").checked && !state.cid) throw Error("请先选择会话");
    if ($("current").checked) args.cid = state.cid;
    for (const [k,id] of [["sender_id","sender"],["start_day","start"],["end_day","end"]]) if ($(id).value) args[k] = $(id).value;
    state.offset = 0; state.searchArgs = args; $("results").replaceChildren();
  }
  const v = ++state.searchVersion;
  const moreResults = $("more-results");
  if (!more) moreResults.hidden = true;
  moreResults.disabled = true;
  let result;
  try {
    result = await api("/api/search",{...state.searchArgs,offset:state.offset});
  } finally {
    if (v === state.searchVersion) moreResults.disabled = false;
  }
  if (v !== state.searchVersion) return;
  for (const hit of result.items) {
    const n = button("",() => { drawer(false); return select(hit.cid,{around_mid:hit.mid}); },"result");
    const c = state.all.find(c => c.cid === hit.cid), summary = el("span",null,"result-info");
    summary.append(el("strong",hit.display_title), el("small",hit.sender_name || hit.sender_id || "未知发送者"), timestamp(hit.tm));
    const head = el("span",null,"result-head");
    head.append(avatar(hit.display_title,hit.cid,c?.kind === "group"),summary,
      el("span",({body:"正文",quote:"引用",forward:"转发",sender:"发送者",file:"附件名"})[hit.highlight.location],"badge"));
    n.append(head,highlight(hit));
    $("results").append(n);
  }
  if (!state.offset && !result.items.length) $("results").append(el("p","没有匹配的消息。试试更短的关键词，或减少筛选条件。","empty"));
  state.offset += result.items.length; moreResults.hidden = !result.has_more;
}

function statusView(s) {
  const view = el("div");
  function section(title, pairs) {
    view.append(el("h3",title)); const list = el("dl");
    for (const [k,v] of pairs) list.append(el("dt",k),el("dd",v ?? "尚无记录"));
    view.append(list);
  }
  const a = s.archive, r = s.reconciliation, gaps = s.gaps_and_runs;
  section("归档概况",[["消息",a.message_count+" 条（本人 "+a.my_message_count+" 条）"],
    ["会话",a.conversation_count+" 个（单聊 "+a.direct_count+"，群聊 "+a.group_count+"）"],
    ["最早消息",a.first_time],["最新消息",a.last_time],["绑定身份",a.bound_profile || "未绑定"]]);
  section("同步水位",[["跨会话扫描",s.watermarks.cross_scan?.tm],["跨会话起点",s.watermarks.cross_floor?.tm],
    ["近期扫描",s.watermarks.recent_scan?.tm],["逐会话扫描",s.watermarks.conv_scan?.tm]]);
  section("逐会话核对",[["已核对",r.checked+" / "+r.total],["最早核对",r.oldest_checked_ts_ms == null ? null :
    new Date(r.oldest_checked_ts_ms).toLocaleString("zh-CN",{timeZone:"Asia/Shanghai"})],["异常会话",r.note_count]]);
  for (const n of r.notes) view.append(el("p",(n.title || n.cid)+" · "+n.sync_note,"detail"));
  const m = s.media.counts;
  section("附件",[["已下载",m.downloaded],["待下载",m.pending],["过期",m.expired],["无权限",m.no_permission],
    ["失败",m.failed],["已落盘（去重）",formatBytes(s.media.downloaded_bytes)]]);
  section("缺口与运行记录",[["未解决缺口",gaps.unresolved_count],["最近运行",gaps.runs.length+" 条"]]);
  for (const g of gaps.gaps) view.append(el("div",[g.scope,[g.window_start,g.window_end].filter(Boolean).join(" 至 "),g.note].join("\n"),"detail"));
  for (const run of gaps.runs) view.append(el("div",["同步 · "+run.started_at,
    run.complete ? "完整" : "未完成","拉取 "+run.fetched+" 条"].filter(Boolean).join("\n"),"detail"));
  return view;
}
$("status").onclick = action(async () => modal("归档状态",statusView(await api("/api/status"))));
$("close-modal").onclick = () => $("modal").close();
function endAlias() {
  $("alias-form").hidden = true;
  $("title").hidden = false;
}
function cancelAlias() { endAlias(); $("alias").focus(); }
$("alias").onclick = () => {
  $("title").hidden = true;
  $("alias-form").hidden = false;
  $("alias-value").value = active()?.alias || "";
  $("alias-value").focus(); $("alias-value").select();
};
$("cancel-alias").onclick = cancelAlias;
$("alias-form").onsubmit = action(async e => {
  e.preventDefault();
  const form = $("alias-form"), save = form.querySelector("button"), version = state.version;
  if (save.disabled) return;
  save.disabled = true;
  try {
    await patch({alias:$("alias-value").value.trim()});
    if (version === state.version && !form.hidden) cancelAlias();
  } finally { save.disabled = false; }
});
$("modal").addEventListener("click", e => {
  if (e.target === $("modal") || ($("modal").classList.contains("lightbox") && e.target.matches(".image-stage, #modal-body"))) $("modal").close();
});
const themeNames = {system:["system","跟随系统"], light:["sun","浅色"], dark:["moon","深色"]};
function themeLabel() {
  const [glyph, name] = themeNames[archiveTheme.mode];
  label($("theme"), glyph, name);
  $("theme").setAttribute("aria-label", "切换主题，当前" + name);
}
themeLabel();
$("theme").onclick = () => { archiveTheme.cycle(); themeLabel(); };
$("search-form").oninput = filterCount;
filterCount();
$("pin").onclick = action(() => patch({is_pinned:!active().is_pinned}));
$("noisy").onclick = action(() => patch({is_noisy:!active().is_noisy}));
$("tabs").onclick = e => {
  if (!e.target.dataset.kind) return;
  state.kind = e.target.dataset.kind;
  for (const b of $("tabs").children) b.setAttribute("aria-pressed",String(b === e.target));
  nav();
};
$("conversation-q").oninput = $("include-noisy").onchange = nav;
$("mobile-nav").onclick = () => document.body.classList.toggle("nav-open");
$("toggle-search").onclick = () => drawer($("drawer").hidden);
$("close-search").onclick = () => drawer(false);
document.onkeydown = e => {
  if ($("modal").open) return; // The native dialog handles Escape and focus restoration.
  if (e.key === "Escape") {
    if (!$("alias-form").hidden) { e.preventDefault(); cancelAlias(); }
    else if (!$("drawer").hidden) { e.preventDefault(); drawer(false); }
    else document.body.classList.remove("nav-open");
    return;
  }
  const shortcut = (e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k";
  if (shortcut || (e.key === "/" && !e.target.matches("input,select,textarea,[contenteditable]"))) {
    e.preventDefault(); setTimeout(() => drawer(true));
  }
};
$("search-form").onsubmit = action(e => { e.preventDefault(); return search(false); });
$("more-results").onclick = action(() => search(true));
$("latest").onclick = $("self").onchange = $("media").onchange = () => select(state.cid);
$("days").onchange = $("day").onchange = e => { if (e.target.value) select(state.cid,{around_day:e.target.value}); };
$("older").onclick = action(() => extend(true));
$("newer").onclick = action(() => extend(false));
stream.onscroll = action(() => {
  if (performance.now() < state.scrollLockUntil) return;
  if (stream.scrollTop <= 2) return extend(true);
  if (stream.scrollTop + stream.clientHeight >= stream.scrollHeight - 2) return extend(false);
});
action(async () => {
  $("messages").replaceChildren(skeleton());
  try { await list(); }
  catch (e) { $("messages").replaceChildren(el("p", e.message, "empty")); return; }
  const params = new URLSearchParams(location.search);
  const cid = params.get("cid") || state.all[0]?.cid;
  const target = params.has("mid") ? {around_mid:params.get("mid")} : params.has("day") ? {around_day:params.get("day")} : {};
  await select(cid,target);
  if (!cid) $("messages").replaceChildren(el("p","归档中还没有会话。完成首次归档后，刷新此页即可阅读。","empty"));
  const people = await api("/api/contacts",{limit:5000});
  $("sender").append(...people.map(p => option(p.display_name + (p.is_self ? "（我）" : ""),p.sender_id)));
})().catch(e => notice(e.message));
