const bridge = window.AstrBotPluginPage;
const $ = (selector, root = document) => root.querySelector(selector);
const app = $("#app");

const state = {
  dashboard: null,
  repositoryDraft: null,
  targetDraft: null,
  toastTimer: null,
};

function node(tag, className = "", text = undefined) {
  const element = document.createElement(tag);
  if (className) element.className = className;
  if (text !== undefined && text !== null) element.textContent = String(text);
  return element;
}

function setText(selector, value, fallback = "—") {
  const element = $(selector);
  if (element) element.textContent = value === undefined || value === null || value === "" ? fallback : String(value);
}

function asNumber(value, fallback = 0) {
  const parsed = Number(value);
  return Number.isFinite(parsed) ? parsed : fallback;
}

function asArray(value) {
  return Array.isArray(value) ? value : [];
}

function formatDate(value, withTime = true) {
  if (value === undefined || value === null || value === "") return "—";
  let date;
  if (typeof value === "number") date = new Date(value < 1e12 ? value * 1000 : value);
  else date = new Date(value);
  if (Number.isNaN(date.getTime())) return String(value);
  const options = withTime
    ? { month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hourCycle: "h23" }
    : { month: "2-digit", day: "2-digit" };
  return new Intl.DateTimeFormat("zh-CN", options).format(date);
}

function formatInterval(seconds) {
  const value = Math.max(0, asNumber(seconds));
  if (!value) return "—";
  if (value % 3600 === 0) return `${value / 3600} 小时`;
  if (value % 60 === 0) return `${value / 60} 分钟`;
  return `${value} 秒`;
}

function formatCountdown(seconds) {
  const value = Math.max(0, Math.floor(asNumber(seconds)));
  if (value < 60) return `${value} 秒后`;
  const minutes = Math.floor(value / 60);
  const remainingSeconds = value % 60;
  if (minutes < 60) return remainingSeconds ? `${minutes} 分 ${remainingSeconds} 秒后` : `${minutes} 分钟后`;
  const hours = Math.floor(minutes / 60);
  const remainingMinutes = minutes % 60;
  return remainingMinutes ? `${hours} 小时 ${remainingMinutes} 分后` : `${hours} 小时后`;
}

function repoName(value) {
  return String(value || "").trim().replace(/^https?:\/\/github\.com\//i, "").replace(/\/$/, "");
}

function targetUmos(value) {
  if (Array.isArray(value)) return value.map((item) => String(item).trim()).filter(Boolean);
  return String(value || "").split(/\r?\n/).map((item) => item.trim()).filter(Boolean);
}

function targetMode(repository) {
  return repository?.target_mode === "specific" || targetUmos(repository?.target_umos).length ? "specific" : "default";
}

async function apiGet(endpoint) {
  const result = await bridge.apiGet(`page/${endpoint}`);
  if (result?.ok === false) throw new Error(result.error || "读取数据失败");
  return result;
}

async function apiPost(endpoint, body = {}) {
  const result = await bridge.apiPost(`page/${endpoint}`, body);
  if (result?.ok === false) throw new Error(result.error || "保存失败");
  return result;
}

function showToast(message, tone = "success") {
  const region = $("#toast-region");
  if (!region) return;
  region.replaceChildren();
  const toast = node("div", `toast toast-${tone}`, message);
  toast.setAttribute("role", tone === "error" ? "alert" : "status");
  region.append(toast);
  window.clearTimeout(state.toastTimer);
  state.toastTimer = window.setTimeout(() => toast.remove(), 4200);
}

function setBusy(button, busy, busyText = "处理中…") {
  if (!button) return () => {};
  const textNode = Array.from(button.childNodes).reverse().find((child) => child.nodeType === Node.TEXT_NODE);
  const originalText = textNode?.textContent ?? button.textContent;
  button.disabled = busy;
  if (busy) {
    if (textNode) textNode.textContent = ` ${busyText}`;
    else button.textContent = busyText;
  }
  return () => {
    button.disabled = false;
    if (textNode) textNode.textContent = originalText;
    else button.textContent = originalText;
  };
}

function statusLabel(status) {
  const normalized = String(status || "").toLowerCase();
  if (["running", "active", "ok", "healthy", "enabled"].includes(normalized)) return "运行中";
  if (["stopped", "disabled", "paused", "off"].includes(normalized)) return "已暂停";
  if (["error", "failed", "unhealthy"].includes(normalized)) return "检查异常";
  return status ? String(status) : "状态未知";
}

function setStatus(status, pluginEnabled, error = "") {
  const normalized = String(status || "").toLowerCase();
  const disabled = pluginEnabled === false || ["stopped", "disabled", "paused", "off"].includes(normalized);
  const failed = Boolean(error) || ["error", "failed", "unhealthy"].includes(normalized);
  const root = $("#live-status");
  const health = $("#health-chip");
  root.classList.toggle("is-paused", disabled);
  root.classList.toggle("is-error", failed);
  health.classList.toggle("is-paused", disabled);
  health.classList.toggle("is-error", failed);
  setText("#status-label", disabled ? "自动检查已暂停" : failed ? "检查需要处理" : statusLabel(status));
  setText("#health-chip", disabled ? "轮询已暂停" : failed ? "最近检查异常" : statusLabel(status));
}

function renderSummary(data) {
  const summary = data.summary || {};
  const repositories = asArray(data.repositories);
  const enabledCount = repositories.filter((item) => item.enabled !== false).length;
  setText("#metric-repositories", summary.repositories ?? repositories.length, "0");
  setText("#metric-enabled", enabledCount, "0");
  setText("#metric-targets", summary.targets ?? asArray(data.targets).filter((item) => item.enabled !== false).length, "0");
  setText("#metric-subscribed", summary.subscribed ?? repositories.length, "0");
  const pending = repositories.reduce((total, item) => total + asNumber(item.pending_notifications), 0);
  setText("#metric-pending", summary.pending ?? pending, "0");

  const lastCheck = formatDate(summary.last_check_at);
  setText("#last-check-value", lastCheck);
  setText("#last-check-label", summary.last_check_at ? lastCheck : "尚无检查记录");
  setText("#next-check-value", summary.next_check_in === undefined || summary.next_check_in === null ? "—" : formatCountdown(summary.next_check_in));
  setStatus(summary.status, data.settings?.enabled, summary.error);

  const rate = summary.rate_limit || {};
  const remaining = rate.remaining;
  const limit = rate.limit;
  const rateText = remaining === undefined || remaining === null || limit === undefined || limit === null
    ? "暂无额度数据"
    : `${remaining} / ${limit}`;
  setText("#rate-limit-text", rateText);
  const fill = $("#rate-limit-fill");
  const percentage = asNumber(limit) > 0 ? Math.max(0, Math.min(100, asNumber(remaining) / asNumber(limit) * 100)) : 0;
  fill.style.width = `${percentage}%`;
  fill.classList.toggle("is-low", percentage < 20);
  setText("#rate-limit-reset", rate.reset_at ? `额度重置 ${formatDate(rate.reset_at)}` : "额度重置时间未知");
  const tokenConfigured = data.settings?.github_token_configured === true;
  setText("#token-state", tokenConfigured ? "Token 已配置" : "Token 未配置");
  $("#token-state").classList.toggle("token-ready", tokenConfigured);

  const error = summary.error;
  const errorBox = $("#system-error");
  errorBox.hidden = !error;
  errorBox.textContent = error ? `最近一次检查：${error}` : "";
}

function eventTypeLabel(type) {
  const normalized = String(type || "").toLowerCase();
  if (normalized.includes("release")) return "Release";
  if (normalized.includes("commit") || normalized.includes("push")) return "Commit";
  if (normalized.includes("error") || normalized.includes("fail")) return "异常";
  if (normalized.includes("check")) return "检查";
  return type || "动态";
}

function eventTone(type, status) {
  const normalized = `${type || ""} ${status || ""}`.toLowerCase();
  if (normalized.includes("error") || normalized.includes("fail")) return "event-rose";
  if (normalized.includes("release")) return "event-amber";
  if (normalized.includes("commit") || normalized.includes("push")) return "event-indigo";
  return "event-teal";
}

function eventStatusLabel(status) {
  const normalized = String(status || "").toLowerCase();
  if (["sent", "success", "ok", "delivered"].includes(normalized)) return "已推送";
  if (["pending", "queued", "retry", "waiting"].includes(normalized)) return "待处理";
  if (["retrying", "retry_in_progress"].includes(normalized)) return "重试中";
  if (["cancelled", "canceled"].includes(normalized)) return "已取消";
  if (["error", "failed", "failure"].includes(normalized)) return "失败";
  return status ? String(status) : "";
}

function renderEvents(events) {
  const list = $("#event-list");
  list.replaceChildren();
  const items = asArray(events).slice(0, 8);
  $("#events-empty").hidden = items.length > 0;
  if (!items.length) return;
  const fragment = document.createDocumentFragment();
  for (const event of items) {
    const article = node("article", "event-item");
    const marker = node("span", `event-marker ${eventTone(event.type, event.status)}`);
    marker.setAttribute("aria-hidden", "true");
    const body = node("div", "event-content");
    const top = node("div", "event-topline");
    const type = node("span", `event-type ${eventTone(event.type, event.status)}`, eventTypeLabel(event.type));
    const time = node("time", "event-time", formatDate(event.at));
    if (event.at) time.dateTime = String(event.at);
    const statusText = eventStatusLabel(event.status);
    if (statusText) top.append(type, node("span", `event-status ${eventTone(event.type, event.status)}`, statusText));
    else top.append(type);
    top.append(time);
    const title = node("strong", "event-title", event.title || event.repo || "检查已完成");
    const repo = node("span", "event-repository", event.repo || "");
    body.append(top, title);
    if (event.repo && event.title && event.title !== event.repo) body.append(repo);
    article.append(marker, body);
    fragment.append(article);
  }
  list.append(fragment);
}

function makeToggle(id, checked, label, onChange) {
  const wrapper = node("label", "target-toggle");
  wrapper.setAttribute("aria-label", label);
  const input = node("input");
  input.type = "checkbox";
  input.checked = checked !== false;
  input.setAttribute("aria-label", label);
  input.id = id;
  input.addEventListener("change", () => onChange(input.checked));
  const visual = node("span", "mini-switch");
  visual.setAttribute("aria-hidden", "true");
  wrapper.append(input, visual);
  return wrapper;
}

function makeIconButton(label, glyph, className = "") {
  const button = node("button", `row-icon-button ${className}`.trim(), glyph);
  button.type = "button";
  button.title = label;
  button.setAttribute("aria-label", label);
  return button;
}

function repoTargetSummary(repository) {
  if (targetMode(repository) === "default") return { label: "全局目标", detail: "使用默认通知会话", tone: "target-default" };
  const umos = targetUmos(repository.target_umos);
  const first = umos[0] || "专属目标";
  return { label: `${umos.length} 个专属目标`, detail: umos.length > 1 ? first : first, tone: "target-specific" };
}

function renderRepositories(repositories) {
  const body = $("#repo-table-body");
  body.replaceChildren();
  const query = $("#repo-search").value.trim().toLowerCase();
  const filter = $("#repo-filter").value;
  const all = asArray(repositories);
  const filtered = all.filter((repository) => {
    if (filter === "enabled" && repository.enabled === false) return false;
    if (filter === "paused" && repository.enabled !== false) return false;
    if (!query) return true;
    const searchable = [repository.name, repository.branch, ...targetUmos(repository.target_umos)].join(" ").toLowerCase();
    return searchable.includes(query);
  });

  setText("#repo-count", filtered.length, "0");
  setText("#repo-result-summary", `显示 ${filtered.length} / ${all.length} 个仓库`);
  const empty = $("#repo-empty");
  empty.hidden = filtered.length > 0;
  if (!all.length) {
    setText("#repo-empty-title", "还没有监控仓库");
    setText("#repo-empty-text", "添加一个 GitHub 仓库，开始接收提交与 Release 通知。");
    $("#empty-add-repository-button").hidden = false;
  } else {
    setText("#repo-empty-title", "没有找到匹配的仓库");
    setText("#repo-empty-text", "试试其他关键词，或调整仓库状态筛选。");
    $("#empty-add-repository-button").hidden = true;
  }
  if (!filtered.length) return;

  const fragment = document.createDocumentFragment();
  for (const repository of filtered) {
    const row = node("tr", repository.enabled === false ? "repo-row is-disabled" : "repo-row");

    const identityCell = node("td", "repo-identity-cell");
    const identity = node("div", "repo-identity");
    const avatar = node("img", "repo-avatar");
    avatar.src = "./assets/logo.svg";
    avatar.alt = "GitHub";
    avatar.loading = "lazy";
    const nameBlock = node("div", "repo-name-block");
    const name = node("strong", "repo-name", repository.name || "未知仓库");
    const branch = node("span", "repo-branch");
    const branchIcon = node("span", "branch-glyph", "⑂");
    branchIcon.setAttribute("aria-hidden", "true");
    branch.append(branchIcon, document.createTextNode(repository.branch || "默认分支"));
    nameBlock.append(name, branch);
    identity.append(avatar, nameBlock);
    identityCell.append(identity);

    const eventsCell = node("td", "events-cell");
    const events = node("div", "event-pills");
    if (repository.watch_commits !== false) events.append(node("span", "event-pill pill-commit", "Commit"));
    if (repository.watch_releases !== false) events.append(node("span", "event-pill pill-release", "Release"));
    if (repository.changelog_enabled !== false) events.append(node("span", "event-pill pill-changelog", "Changelog"));
    if (!events.childElementCount) events.append(node("span", "muted-value", "未选择事件"));
    eventsCell.append(events);

    const targetCell = node("td", "target-cell");
    const target = repoTargetSummary(repository);
    const targetBlock = node("div", "target-summary");
    targetBlock.append(node("span", `target-badge ${target.tone}`, target.label));
    targetBlock.append(node("span", "target-detail", target.detail));
    targetCell.append(targetBlock);

    const activityCell = node("td", "activity-cell");
    const activity = node("div", "activity-summary");
    const release = repository.last_release;
    const latest = release || repository.last_commit_at;
    const latestText = release && typeof release === "object"
      ? release.tag_name || release.name || "Release"
      : release || "最近提交";
    const latestAt = release && typeof release === "object"
      ? release.published_at || release.at || repository.last_commit_at
      : repository.last_commit_at;
    activity.append(node("strong", "activity-title", latest ? latestText : "等待首次检查"));
    activity.append(node("span", "activity-date", latest ? formatDate(latestAt) : "暂无动态"));
    if (asNumber(repository.pending_notifications) > 0) {
      activity.append(node("span", "pending-badge", `${asNumber(repository.pending_notifications)} 条待处理`));
    }
    activityCell.append(activity);

    const actionsCell = node("td", "actions-cell");
    const actions = node("div", "row-actions");
    const toggle = makeToggle(`repo-enabled-${encodeURIComponent(repository.name || "repo")}`, repository.enabled, `${repository.name} 启用状态`, async (enabled) => {
      await saveRepository({ ...repository, enabled });
    });
    const edit = makeIconButton("编辑仓库", "⋯");
    edit.addEventListener("click", () => openRepositoryDialog(repository));
    actions.append(toggle, edit);
    actionsCell.append(actions);

    row.append(identityCell, eventsCell, targetCell, activityCell, actionsCell);
    fragment.append(row);
  }
  body.append(fragment);
}

function renderTargets(targets) {
  const list = $("#target-list");
  list.replaceChildren();
  const items = asArray(targets);
  $("#targets-empty").hidden = items.length > 0;
  $("#target-add-secondary").hidden = items.length === 0;
  if (!items.length) return;
  const fragment = document.createDocumentFragment();
  items.forEach((target, index) => {
    const item = node("article", target.enabled === false ? "target-item is-disabled" : "target-item");
    const avatar = node("span", "target-avatar", String(target.umo || "?").slice(0, 1).toUpperCase());
    avatar.setAttribute("aria-hidden", "true");
    const details = node("div", "target-details");
    const value = node("strong", "target-umo", target.umo || "未知会话");
    value.title = target.umo || "";
    const platform = String(target.umo || "").split(":")[0] || "消息平台";
    details.append(value, node("span", "target-platform", platform));
    const toggle = makeToggle(`target-enabled-${index}`, target.enabled, `启用会话 ${target.umo}`, async (enabled) => {
      await saveTarget({ ...target, enabled });
    });
    const edit = makeIconButton("编辑通知会话", "⋯");
    edit.addEventListener("click", () => openTargetDialog(target));
    item.append(avatar, details, toggle, edit);
    fragment.append(item);
  });
  list.append(fragment);
}

function renderDashboard(data) {
  state.dashboard = data || {};
  renderSummary(state.dashboard);
  renderRepositories(state.dashboard.repositories);
  renderTargets(state.dashboard.targets);
  renderEvents(state.dashboard.recent_events);
  const settings = state.dashboard.settings || {};
  $("#plugin-enabled").checked = settings.enabled !== false;
  $("#poll-interval").value = Math.max(60, asNumber(settings.poll_interval_seconds, 300));
  setText("#footer-interval", formatInterval(settings.poll_interval_seconds || 300));
  app.setAttribute("aria-busy", "false");
}

async function loadDashboard({ quiet = false } = {}) {
  if (!quiet) app.setAttribute("aria-busy", "true");
  try {
    const data = await apiGet("dashboard");
    if (!data || typeof data !== "object") throw new Error("Dashboard 返回了无法识别的数据");
    renderDashboard(data);
    return data;
  } catch (error) {
    app.setAttribute("aria-busy", "false");
    const message = error instanceof Error ? error.message : "无法读取订阅数据";
    if (!state.dashboard) {
      setText("#status-label", "连接失败");
      setText("#health-chip", "无法连接");
      $("#health-chip").classList.add("is-error");
      $("#repo-empty").hidden = false;
      setText("#repo-empty-title", "暂时无法连接到插件");
      setText("#repo-empty-text", "请确认 AstrBot 已启动且插件 API 可用，然后重试。");
      $("#empty-add-repository-button").hidden = true;
    }
    const errorBox = $("#system-error");
    errorBox.hidden = false;
    errorBox.textContent = message;
    if (!quiet) showToast(`读取失败：${message}`, "error");
    return null;
  }
}

function setTargetModeFields() {
  const selected = $("input[name='target_mode']:checked", $("#repository-form"))?.value;
  const specific = selected === "specific";
  $("#repository-target-umos").disabled = !specific;
  $("#repository-target-umos").required = false;
  $(".target-umos-label").classList.toggle("is-muted", !specific);
  const help = $("#repository-target-help");
  if (help) help.textContent = specific
    ? "每行填写一个 UMO；留空表示此仓库暂不向任何会话推送。"
    : "使用右侧全局目标；也可以在聊天中使用「看会话」获取 UMO。";
}

function openRepositoryDialog(repository = null) {
  state.repositoryDraft = repository ? { ...repository } : null;
  const form = $("#repository-form");
  form.reset();
  const editing = Boolean(repository);
  setText("#repository-dialog-title", editing ? "编辑仓库" : "添加仓库");
  $("#repository-name").value = repository?.name || "";
  $("#repository-name").readOnly = editing;
  $("#repository-branch").value = repository?.branch || "";
  $("#repository-enabled").checked = repository?.enabled !== false;
  $("#watch-commits").checked = repository?.watch_commits !== false;
  $("#watch-releases").checked = repository?.watch_releases !== false;
  $("#watch-changelog").checked = repository?.changelog_enabled !== false;
  const mode = targetMode(repository);
  const radio = $(`input[name='target_mode'][value='${mode}']`, form);
  if (radio) radio.checked = true;
  $("#repository-target-umos").value = targetUmos(repository?.target_umos).join("\n");
  $("#delete-repository-button").hidden = !editing;
  $("#save-repository-button").textContent = editing ? "保存修改" : "保存仓库";
  setTargetModeFields();
  $("#repository-dialog").showModal();
  window.setTimeout(() => $("#repository-name").focus(), 30);
}

function openTargetDialog(target = null) {
  state.targetDraft = target ? { ...target } : null;
  const form = $("#target-form");
  form.reset();
  const editing = Boolean(target);
  setText("#target-dialog-title", editing ? "编辑通知会话" : "添加通知会话");
  $("#target-umo").value = target?.umo || "";
  $("#target-umo").readOnly = editing;
  $("#target-enabled").checked = target?.enabled !== false;
  $("#delete-target-button").hidden = !editing;
  $("#save-target-button").textContent = editing ? "保存修改" : "保存会话";
  $("#target-dialog").showModal();
  window.setTimeout(() => $("#target-umo").focus(), 30);
}

function closeDialog(id) {
  const dialog = document.getElementById(id);
  if (dialog?.open) dialog.close();
}

async function saveRepository(repository) {
  const payload = {
    action: "upsert",
    name: repoName(repository.name),
    branch: String(repository.branch || "").trim(),
    enabled: repository.enabled !== false,
    watch_commits: repository.watch_commits !== false,
    watch_releases: repository.watch_releases !== false,
    changelog_enabled: repository.changelog_enabled !== false,
    target_mode: repository.target_mode === "specific" ? "specific" : "default",
    target_umos: targetUmos(repository.target_umos),
  };
  try {
    await apiPost("repositories", payload);
    closeDialog("repository-dialog");
    showToast("仓库设置已保存");
    await loadDashboard({ quiet: true });
  } catch (error) {
    showToast(error instanceof Error ? error.message : "保存仓库失败", "error");
  }
}

async function deleteRepository(repository) {
  if (!repository?.name) return;
  if (!window.confirm(`确定删除 ${repository.name} 的监控配置吗？`)) return;
  try {
    await apiPost("repositories", { action: "delete", name: repository.name });
    closeDialog("repository-dialog");
    showToast("仓库已删除");
    await loadDashboard({ quiet: true });
  } catch (error) {
    showToast(error instanceof Error ? error.message : "删除仓库失败", "error");
  }
}

async function saveTarget(target) {
  try {
    await apiPost("targets", { action: "upsert", umo: String(target.umo || "").trim(), enabled: target.enabled !== false });
    closeDialog("target-dialog");
    showToast("通知会话已保存");
    await loadDashboard({ quiet: true });
  } catch (error) {
    showToast(error instanceof Error ? error.message : "保存通知会话失败", "error");
  }
}

async function deleteTarget(target) {
  if (!target?.umo) return;
  if (!window.confirm("确定删除这个全局通知会话吗？使用全局目标的仓库将不再向该会话发送。")) return;
  try {
    await apiPost("targets", { action: "delete", umo: target.umo });
    closeDialog("target-dialog");
    showToast("通知会话已删除");
    await loadDashboard({ quiet: true });
  } catch (error) {
    showToast(error instanceof Error ? error.message : "删除通知会话失败", "error");
  }
}

async function saveSettings(event) {
  event.preventDefault();
  const button = $("#settings-form button[type='submit']");
  const restore = setBusy(button, true, "保存中…");
  try {
    const interval = Math.max(60, Math.min(86400, asNumber($("#poll-interval").value, 300)));
    await apiPost("settings", { enabled: $("#plugin-enabled").checked, poll_interval_seconds: interval });
    showToast("检查设置已保存");
    await loadDashboard({ quiet: true });
  } catch (error) {
    showToast(error instanceof Error ? error.message : "保存设置失败", "error");
  } finally {
    restore();
  }
}

async function runCheck() {
  const button = $("#check-button");
  const restore = setBusy(button, true, "检查中…");
  try {
    await apiPost("check", {});
    showToast("已开始检查仓库");
    await loadDashboard({ quiet: true });
  } catch (error) {
    showToast(error instanceof Error ? error.message : "启动检查失败", "error");
  } finally {
    restore();
  }
}

function bindEvents() {
  $("#refresh-button").addEventListener("click", async () => {
    const button = $("#refresh-button");
    button.classList.add("is-spinning");
    await loadDashboard();
    button.classList.remove("is-spinning");
  });
  $("#check-button").addEventListener("click", runCheck);
  $("#add-repository-button").addEventListener("click", () => openRepositoryDialog());
  $("#empty-add-repository-button").addEventListener("click", () => openRepositoryDialog());
  $("#add-target-button").addEventListener("click", () => openTargetDialog());
  $("#target-add-secondary").addEventListener("click", () => openTargetDialog());
  $("#settings-form").addEventListener("submit", saveSettings);
  $("#repo-search").addEventListener("input", () => renderRepositories(state.dashboard?.repositories));
  $("#repo-filter").addEventListener("change", () => renderRepositories(state.dashboard?.repositories));
  $("#guide-add-link").addEventListener("click", (event) => {
    event.preventDefault();
    $("#repositories-title").scrollIntoView({ behavior: "smooth", block: "start" });
    window.setTimeout(() => openRepositoryDialog(), 220);
  });

  $("#repository-form").addEventListener("change", (event) => {
    if (event.target.name === "target_mode") setTargetModeFields();
  });
  $("#repository-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const form = event.currentTarget;
    const name = repoName($("#repository-name").value);
    if (!/^[^/\s]+\/[^/\s]+$/.test(name)) {
      showToast("仓库地址请使用 owner/repository 格式", "error");
      return;
    }
    const mode = $("input[name='target_mode']:checked", form)?.value || "default";
    await saveRepository({
      name,
      branch: $("#repository-branch").value,
      enabled: $("#repository-enabled").checked,
      watch_commits: $("#watch-commits").checked,
      watch_releases: $("#watch-releases").checked,
      changelog_enabled: $("#watch-changelog").checked,
      target_mode: mode,
      target_umos: mode === "specific" ? targetUmos($("#repository-target-umos").value) : [],
    });
  });
  $("#delete-repository-button").addEventListener("click", () => deleteRepository(state.repositoryDraft));

  $("#target-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const umo = $("#target-umo").value.trim();
    if (umo.split(":").length < 3) {
      showToast("请填写完整的 UMO，例如 default:GroupMessage:123456789", "error");
      return;
    }
    await saveTarget({ umo, enabled: $("#target-enabled").checked });
  });
  $("#delete-target-button").addEventListener("click", () => deleteTarget(state.targetDraft));

  document.querySelectorAll("[data-close-dialog]").forEach((button) => {
    button.addEventListener("click", () => closeDialog(button.dataset.closeDialog));
  });
  document.querySelectorAll("dialog").forEach((dialog) => {
    dialog.addEventListener("click", (event) => {
      if (event.target === dialog) dialog.close();
    });
  });
  document.addEventListener("keydown", (event) => {
    if (event.key === "/" && !["INPUT", "TEXTAREA"].includes(document.activeElement?.tagName)) {
      event.preventDefault();
      $("#repo-search").focus();
    }
  });
}

async function start() {
  try {
    await bridge.ready();
    bindEvents();
    await loadDashboard();
  } catch (error) {
    app.setAttribute("aria-busy", "false");
    const message = error instanceof Error ? error.message : "页面初始化失败";
    setText("#status-label", "连接失败");
    setText("#health-chip", "无法连接");
    const errorBox = $("#system-error");
    errorBox.hidden = false;
    errorBox.textContent = message;
  }
}

start();
