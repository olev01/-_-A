"use strict";

const $ = (id) => document.getElementById(id);
const activeStatuses = new Set(["queued", "running"]);
const controlCharacters = /[\x00-\x1f\uD800-\uDFFF]/u;
const deliveryLabels = {
  in_app: "已推送至页面",
  email_pending: "已推送至页面，邮件待发送",
  email_sent: "已推送至页面和邮箱",
  email_failed: "已推送至页面，邮件发送失败",
  email_uncertain: "已推送至页面，邮件状态待确认",
};

let config;
let configRequest;
let configTimer;
let profile;
let history = [];
let sessionVersion = 0;
let displayedHistory;
let historyRequest;
let stream;
let pollTimer;
let requestedRun;
let saving = false;
const watchedJobs = new Set();
const announcedJobs = new Set();

class ApiError extends Error {
  constructor(message, status) {
    super(message);
    this.status = status;
  }
}

async function api(path, method = "GET", body) {
  let response;
  try {
    response = await fetch(path, {
      method,
      cache: "no-store",
      ...(body === undefined ? {} : {
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify(body),
      }),
    });
  } catch {
    throw new ApiError("连接失败，请稍后重试。", 0);
  }
  if (response.status === 204) return {};
  const data = await response.json().catch(() => null);
  if (!response.ok || !data) {
    throw new ApiError(data?.error || "暂时无法完成操作，请稍后重试。", response.status);
  }
  return data;
}

function message(id, value, error = false) {
  const element = $(id);
  element.textContent = value;
  element.classList.toggle("error-text", error);
  element.hidden = !value;
}

function notice(value, error = false) {
  message("notice", value, error);
  $("announcements").textContent = value;
}

function localTime(iso, showTime = false) {
  if (!iso) return "";
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return "";
  const options = {month: "long", day: "numeric"};
  if (showTime) Object.assign(options, {hour: "2-digit", minute: "2-digit", hour12: false});
  try {
    return new Intl.DateTimeFormat("zh-CN", {...options, timeZone: config?.timezone}).format(date);
  } catch {
    return new Intl.DateTimeFormat("zh-CN", options).format(date);
  }
}

function briefingDate(value) {
  const parts = /^(\d{4})-(\d{2})-(\d{2})$/.exec(value || "");
  return parts ? `${parts[1]}年${Number(parts[2])}月${Number(parts[3])}日` : localTime(value);
}

function renderSchedule() {
  if (!profile) return;
  const {timezone, delivery_time: time, next_delivery_at: next} = config || {};
  const channels = profile.email_delivery && config?.email_delivery_available ? "页面和邮箱" : "页面内";
  $("next-delivery").textContent = !profile.enabled ? "每日订阅已暂停" : localTime(next, true) || time || "暂时无法获取";
  const recurring = time && timezone ? `每天 ${time}（${timezone}） · ${channels}推送` : "";
  $("schedule-note").textContent = recurring && !profile.enabled ? `恢复订阅后${recurring}` : recurring;
  $("email-hint").textContent = config?.email_delivery_available
    ? "开启后，简报也会发送至当前邮箱。"
    : "邮件推送暂不可用。简报仍会推送到页面。";
}

function updateControls() {
  if (!profile) return;
  const unavailable = config?.model_configured === false;
  const active = history.find((item) => activeStatuses.has(item.status));
  const busy = Boolean(requestedRun || active);
  const doingDemo = requestedRun ? requestedRun === "demo" : active?.tool_demo === true;
  $("run").disabled = $("demo").disabled = busy || unavailable;
  $("run").textContent = busy && !doingDemo ? "正在生成…" : "立即生成";
  $("demo").textContent = busy && doingDemo ? "正在演示…" : "工具演示";
  $("run-hint").textContent = unavailable
    ? "配置 DEEPSEEK_API_KEY 并重启应用后即可生成简报"
    : "使用已保存的订阅偏好";
  $("save").disabled = saving;
  $("save").textContent = saving ? "正在保存…" : "保存偏好";
  for (const id of ["identity", "topics", "keywords", "enabled"]) $(id).disabled = saving;
  $("email-delivery").disabled = saving || !config?.email_delivery_available;
}

function renderProfile(next) {
  profile = next;
  $("account-email").textContent = profile.email;
  $("identity").value = profile.identity ?? "";
  $("topics").value = profile.topics.join("、");
  $("keywords").value = profile.keywords.join("、");
  $("enabled").checked = profile.enabled;
  $("email-delivery").checked = profile.email_delivery;
  renderSchedule();
  updateControls();
}

function scheduleConfigRefresh(retry = false) {
  window.clearTimeout(configTimer);
  if (!profile) return;
  const deadline = Date.parse(config?.next_delivery_at);
  const delay = retry || !Number.isFinite(deadline) ? 60_000 : Math.max(1000, deadline - Date.now() + 500);
  configTimer = window.setTimeout(loadConfig, Math.min(delay, 86_400_000));
}

function loadConfig() {
  if (configRequest) return configRequest;
  configRequest = api("/api/config").then((next) => {
    config = next;
    renderSchedule();
    updateControls();
    scheduleConfigRefresh();
  }).catch(() => scheduleConfigRefresh(true)).finally(() => {
    configRequest = undefined;
  });
  return configRequest;
}

function closeStream() {
  stream?.close();
  stream = undefined;
  window.clearTimeout(pollTimer);
  window.clearTimeout(configTimer);
}

function showWelcome(focus = false) {
  sessionVersion += 1;
  closeStream();
  profile = undefined;
  history = [];
  historyRequest = undefined;
  displayedHistory = undefined;
  requestedRun = undefined;
  saving = false;
  watchedJobs.clear();
  announcedJobs.clear();
  $("briefings").replaceChildren();
  $("boot-status").hidden = true;
  $("dashboard").hidden = true;
  $("account").hidden = true;
  $("sign-in").hidden = false;
  $("email").value = "";
  $("identity").value = "";
  message("session-status", "");
  message("save-status", "");
  notice("");
  if (focus) $("email").focus();
}

function sessionExpired(error) {
  if (error.status !== 401) return false;
  showWelcome(true);
  message("session-status", "请重新输入邮箱以继续。", true);
  return true;
}

function showDashboard(next) {
  sessionVersion += 1;
  $("boot-status").hidden = true;
  $("sign-in").hidden = true;
  $("account").hidden = false;
  $("dashboard").hidden = false;
  message("history-status", "正在读取简报…");
  renderProfile(next);
  refreshHistory();
  connectPush();
  loadConfig();
}

function node(tag, value, className) {
  const element = document.createElement(tag);
  if (className) element.className = className;
  if (value) element.textContent = value;
  return element;
}

function safeUrl(value) {
  try {
    const url = new URL(value);
    if ((url.protocol === "https:" || url.protocol === "http:") && !url.username && !url.password) return url.href;
  } catch {
    return null;
  }
  return null;
}

function newsItem(item) {
  const row = node("li", "", "news-item");
  const heading = node("h3");
  const url = safeUrl(item.url);
  if (url) {
    const link = node("a", item.title);
    link.href = url;
    link.target = "_blank";
    link.rel = "noopener noreferrer";
    heading.append(link);
  } else {
    heading.textContent = item.title;
  }
  row.append(heading);
  const meta = [item.source, localTime(item.published_at)].filter(Boolean).join(" · ");
  if (meta) row.append(node("p", meta, "news-meta"));
  if (item.summary) row.append(node("p", item.summary, "news-summary"));
  if (item.reason) row.append(node("p", `相关性 · ${item.reason}`, "news-reason"));
  return row;
}

function briefingCard(briefing, open) {
  const isActive = activeStatuses.has(briefing.status);
  const failed = briefing.status === "failed";
  const fallback = briefing.tool_demo
    ? {queued: "工具演示等待开始", running: "正在执行工具演示", failed: "工具演示失败"}
    : {queued: "简报等待生成", running: "正在生成简报", failed: "简报生成失败"};
  const dateLabel = [briefingDate(briefing.date), briefing.tool_demo && "工具演示"].filter(Boolean).join(" · ");
  const card = node("details", "", "panel briefing");
  card.dataset.id = briefing.id;
  card.open = open;
  card.classList.toggle("job-active", isActive);
  card.classList.toggle("job-failed", failed);
  const label = node("summary");
  label.append(
    node("span", briefing.headline || fallback[briefing.status] || (briefing.tool_demo ? "工具演示" : "AI 每日简报"), "briefing-heading"),
    node("span", dateLabel, "briefing-date"),
  );
  const content = node("div", "", "briefing-content");
  if (failed) {
    content.append(node("p", briefing.error || "请稍后重试。", "briefing-overview error-text"));
  } else if (isActive) {
    const status = briefing.status === "queued" ? "请求已加入队列。"
      : briefing.tool_demo ? "可在应用终端查看正在执行的工具调用。" : "Agent 正在检索并筛选新闻。";
    content.append(node("p", status, "briefing-overview"));
  } else {
    if (briefing.overview) content.append(node("p", briefing.overview, "briefing-overview"));
    if (briefing.items?.length) {
      const items = node("ul", "", "news-list");
      items.append(...briefing.items.map(newsItem));
      content.append(items);
    } else if (!briefing.overview) {
      content.append(node("p", "这份简报没有找到符合订阅偏好的新闻。", "briefing-overview"));
    }
    const delivery = deliveryLabels[briefing.delivery_status];
    if (delivery) content.append(node("p", delivery, "briefing-delivery"));
  }
  card.append(label, content);
  return card;
}

function renderHistory() {
  const snapshot = JSON.stringify(history);
  if (displayedHistory === snapshot) return;
  displayedHistory = snapshot;
  const list = $("briefings");
  const expanded = new Map([...list.children].map((card) => [card.dataset.id, card.open]));
  list.replaceChildren(...history.map((item, index) => briefingCard(item, expanded.get(String(item.id)) ?? (index === 0))));
}

function announceJob(briefing) {
  if ((briefing.status !== "completed" && briefing.status !== "failed") || announcedJobs.has(briefing.id)) return;
  announcedJobs.add(briefing.id);
  if (briefing.status === "failed") {
    const failure = briefing.tool_demo ? "工具演示失败" : "简报生成失败";
    notice(briefing.error ? `${failure}。${briefing.error}` : `${failure}，请稍后重试。`, true);
  } else if (briefing.tool_demo) {
    notice("工具演示已完成，可在应用终端查看调用记录。");
  } else {
    const headline = briefing.headline;
    notice(headline ? `新简报已送达《${headline}》。` : "新简报已送达，可在简报历史中查看。");
  }
  loadConfig();
}

function schedulePoll() {
  window.clearTimeout(pollTimer);
  if (profile && history.some((item) => activeStatuses.has(item.status))) {
    pollTimer = window.setTimeout(() => refreshHistory(), 2500);
  }
}

function refreshHistory(again = false) {
  const version = sessionVersion;
  if (!profile) return;
  if (historyRequest) {
    return again ? historyRequest.then(() => version === sessionVersion && refreshHistory()) : historyRequest;
  }
  $("refresh").disabled = true;
  historyRequest = api("/api/briefings").then((payload) => {
    if (version !== sessionVersion) return;
    history = payload.briefings;
    for (const item of history) {
      if (activeStatuses.has(item.status)) watchedJobs.add(item.id);
      else if (watchedJobs.delete(item.id)) announceJob(item);
    }
    renderHistory();
    message("history-status", history.length ? "" : "还没有简报。可以立即生成一份，或等待下一次自动推送。");
    updateControls();
  }).catch((error) => {
    if (version === sessionVersion && !sessionExpired(error)) message("history-status", error.message, true);
  }).finally(() => {
    if (version === sessionVersion) {
      historyRequest = undefined;
      $("refresh").disabled = false;
      schedulePoll();
    }
  });
  return historyRequest;
}

function connectPush() {
  if (typeof EventSource !== "function") return;
  const connection = new EventSource("/api/events");
  stream = connection;
  connection.addEventListener("open", () => {
    if (stream === connection) refreshHistory(true);
  });
  connection.addEventListener("briefing", (event) => {
    if (stream !== connection) return;
    try {
      announceJob(JSON.parse(event.data));
    } catch {
      // A history refresh still retrieves the latest state if an event is malformed.
    }
    refreshHistory(true);
  });
}

function preferenceList(value, label) {
  const entries = new Map();
  for (const entry of value.split(/[,，、\r\n]+/).map((item) => item.trim()).filter(Boolean)) {
    if ([...entry].length > 60 || controlCharacters.test(entry)) {
      throw new Error(`${label}每项最多 60 个字符，请删除控制字符。`);
    }
    const normalized = entry.toLowerCase();
    if (!entries.has(normalized)) entries.set(normalized, entry);
  }
  if (entries.size > 20) throw new Error(`${label}最多可填写 20 项。`);
  return [...entries.values()];
}

$("session-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  $("continue").disabled = true;
  message("session-status", "正在加载订阅…");
  try {
    const payload = await api("/api/session", "POST", {email: $("email").value.trim()});
    showDashboard(payload.profile);
    $("main").focus();
  } catch (error) {
    message("session-status", error.message, true);
  } finally {
    $("continue").disabled = false;
  }
});

$("sign-out").addEventListener("click", async () => {
  $("sign-out").disabled = true;
  try {
    await api("/api/session", "DELETE");
    showWelcome(true);
  } catch (error) {
    if (!sessionExpired(error)) notice(error.message, true);
  } finally {
    $("sign-out").disabled = false;
  }
});

$("preferences-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const version = sessionVersion;
  message("save-status", "");
  try {
    const identity = $("identity").value.trim();
    if ([...identity].length > 60 || controlCharacters.test(identity)) {
      $("identity").focus();
      throw new Error("身份最多填写 60 个字符，请使用普通文本。");
    }
    const preferences = {
      identity,
      topics: preferenceList($("topics").value, "关注话题"),
      keywords: preferenceList($("keywords").value, "关键词"),
      enabled: $("enabled").checked,
      email_delivery: $("email-delivery").checked,
    };
    saving = true;
    updateControls();
    const payload = await api("/api/profile", "PUT", preferences);
    if (version === sessionVersion) {
      renderProfile(payload.profile);
      message("save-status", "偏好已保存。");
      loadConfig();
    }
  } catch (error) {
    if (version === sessionVersion && !sessionExpired(error)) message("save-status", error.message, true);
  } finally {
    if (version === sessionVersion) {
      saving = false;
      updateControls();
    }
  }
});

async function requestBriefing(mode) {
  const version = sessionVersion;
  const demo = mode === "demo";
  requestedRun = mode;
  updateControls();
  notice(demo ? "正在提交工具演示…" : "正在提交生成请求…");
  try {
    const {briefing} = await api(`/api/briefings/${mode}`, "POST");
    if (version !== sessionVersion) return;
    if (activeStatuses.has(briefing.status)) {
      if (!announcedJobs.has(briefing.id)) {
        watchedJobs.add(briefing.id);
        const current = history.find((item) => item.id === briefing.id);
        if (!current || activeStatuses.has(current.status)) {
          history = [briefing, ...history.filter((item) => item.id !== briefing.id)];
          renderHistory();
          message("history-status", "");
          notice(briefing.tool_demo ? "工具演示已提交，可在应用终端查看调用记录。" : "生成请求已提交，简报完成后会显示在这里。");
        }
      }
    } else if (announcedJobs.has(briefing.id)) {
      notice(briefing.tool_demo ? "工具演示记录已更新，可在简报历史中查看。" : "这份简报已更新，可在简报历史中查看。");
    } else {
      announceJob(briefing);
    }
    refreshHistory(true);
  } catch (error) {
    if (version === sessionVersion && !sessionExpired(error)) notice(error.message, true);
  } finally {
    if (version === sessionVersion) {
      requestedRun = undefined;
      updateControls();
    }
  }
}

$("run").addEventListener("click", () => requestBriefing("run"));
$("demo").addEventListener("click", () => requestBriefing("demo"));
$("refresh").addEventListener("click", () => refreshHistory());
document.addEventListener("visibilitychange", () => {
  if (profile && !document.hidden && (!config || Date.parse(config.next_delivery_at) <= Date.now())) loadConfig();
});

async function start() {
  loadConfig();
  try {
    const payload = await api("/api/profile");
    showDashboard(payload.profile);
  } catch (error) {
    showWelcome();
    if (error.status !== 401) message("session-status", error.message, true);
  }
}

start();
