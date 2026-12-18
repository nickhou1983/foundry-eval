"use strict";

const $ = (id) => document.getElementById(id);
const outcomes = {
  passed: "通过", not_passed: "未通过", unscorable: "不可评分", failed: "执行失败",
  needs_reconciliation: "待核对", ignored: "已忽略", pending: "进行中",
  error: "评估器异常", not_scored: "没有布尔判定",
};
const evidence = {
  missing: "未找到本次结果文件；可能还未完成，或没有生成逐项结果。",
  not_attributed: "无法把评估输出唯一归属到本任务，不显示未经核实的理由。",
  invalid: "结果文件格式无法解析，不显示推测理由。",
  too_large: "结果文件超出看板读取上限。",
};
const routeLabel = (route) => ({main: "主轨", child: "子轨"})[route] || "未分轨";
const date = new Intl.DateTimeFormat("zh-CN", {dateStyle: "short", timeStyle: "short"});
const percentage = new Intl.NumberFormat("zh-CN", {style: "percent", maximumFractionDigits: 1});
let token = "";
let page = 0;
let listRequest;
let detailRequest;

function node(tag, value, className) {
  const element = document.createElement(tag);
  if (value != null) element.textContent = value;
  if (className) element.className = className;
  return element;
}

function badge(outcome) {
  return node("span", outcomes[outcome] || "未知", `tag ${outcome}`);
}

async function get(path, signal) {
  const response = await fetch(`/dashboard/api${path}`, {
    headers: {Authorization: `Bearer ${token}`}, signal, cache: "no-store", redirect: "error",
  });
  if (response.status === 401 && !signal.aborted) {
    lock();
    $("notice").textContent = "只读令牌无效或已更换。";
    return null;
  }
  if (!response.ok) throw new Error(`HTTP ${response.status}`);
  return response.json();
}

function lock() {
  token = "";
  page = 0;
  listRequest?.abort();
  detailRequest?.abort();
  $("workspace").hidden = true;
  $("login").hidden = false;
  for (const id of ["summary", "issues", "analysis", "analysis-count", "tasks", "history", "history-count",
    "detail", "notice", "page-label"]) {
    $(id).replaceChildren();
  }
  $("token").focus();
}

function resetDetail(message) {
  detailRequest?.abort();
  $("detail").replaceChildren(node("p", message, "muted"));
}

function renderOverview(data) {
  const c = data.counts;
  const scored = c.passed + c.not_passed;
  const stats = [
    ["通过率（已评分）", scored ? percentage.format(c.passed / scored) : "—"],
    ["通过", c.passed], ["未通过", c.not_passed], ["不可评分", c.unscorable],
    ["执行失败 / 待核对", c.failed + c.needs_reconciliation], ["进行中", c.pending],
  ];
  $("summary").replaceChildren(...stats.map(([label, count]) => {
    const card = node("div", null, "panel stat");
    card.append(node("span", label), node("strong", count));
    return card;
  }));
  const analysis = data.analysis;
  $("analysis-count").textContent = `最多取近期 12 条未通过任务；本次 ${analysis.analyzed}/${analysis.sampled} 条可分析。仅统计主指标。`;
  $("analysis").replaceChildren(...(analysis.metrics.length ? analysis.metrics.map(({name, count}) =>
    node("li", `${count} 条 · ${name}`)) : [node("li", "没有可归属的未通过主指标。", "muted")]));
  $("issues").replaceChildren(...(data.issues.length ? data.issues.map(({reason, count}) =>
    node("li", `${count} 次 · ${reason || "未记录原因"}`)) : [node("li", "没有已记录的运行问题。", "muted")]));
  const historical = data.history;
  $("history-panel").hidden = historical.length === 0;
  $("history-count").textContent = `已恢复 ${historical.length} 条：${historical.filter(({outcome}) =>
    outcome === "passed").length} 条通过。仅包含可验证的已完成报告，不计入当前 Worker 统计。`;
  $("history").replaceChildren(...historical.map((task) => taskButton(task, "history")));
  $("tasks").replaceChildren(...(data.tasks.length ? data.tasks.map((task) => taskButton(task, "tasks")) :
    [node("li", "当前筛选没有任务。", "muted")]));
  $("prev").disabled = page === 0;
  $("next").disabled = !data.has_more || page === 10000;
  $("page-label").textContent = `第 ${page + 1} 页`;
}

function taskButton(task, collection) {
  const li = node("li");
  const button = node("button", null, "plain task");
  button.type = "button";
  button.setAttribute("aria-pressed", "false");
  const label = collection === "history" ? task.id.replace(/^evalrun_/, "").slice(0, 12) : task.id.slice(0, 12);
  button.append(node("span", `${routeLabel(task.route)} · ${label}`),
    badge(task.outcome), node("small", date.format(new Date(task.updated * 1000)), "muted"));
  button.addEventListener("click", () => loadDetail(task.id, collection, button));
  li.append(button);
  return li;
}

async function loadList() {
  listRequest?.abort();
  resetDetail("选择一条任务，查看评分、阈值和评估器理由。");
  $("tasks").replaceChildren();
  $("history-panel").hidden = true;
  $("prev").disabled = true;
  $("next").disabled = true;
  const request = new AbortController();
  listRequest = request;
  $("notice").textContent = "正在读取评估结果…";
  try {
    const query = new URLSearchParams({route: $("route").value, outcome: $("outcome").value, page});
    const data = await get(`/tasks?${query}`, request.signal);
    if (!data || request.signal.aborted) return;
    renderOverview(data);
    $("login").hidden = true;
    $("workspace").hidden = false;
    $("notice").textContent = "";
  } catch (error) {
    if (request.signal.aborted) return;
    for (const id of ["summary", "issues", "analysis", "analysis-count", "page-label"]) $(id).replaceChildren();
    $("notice").textContent = `无法读取评估列表（${error.message}）。`;
  }
}

function renderDetail({task, evidence: state, metrics, historical}) {
  const detail = $("detail");
  detail.replaceChildren(badge(task.outcome), node("p",
    historical ? `Foundry 运行 ${task.id}` : `任务 ${task.id}`, "muted"));
  if (!historical) detail.append(node("p", `Worker 状态：${task.status} · 重试 ${task.attempts} 次`, "muted"));
  if (task.reason) detail.append(node("p", `Worker 记录：${task.reason}`));
  if (state !== "available" || metrics.length === 0) {
    detail.append(node("p", evidence[state] || "评估器没有返回指标。", "muted"));
    return;
  }
  const missed = metrics.filter((metric) => metric.primary && metric.outcome === "not_passed");
  if (task.outcome === "not_passed" && missed.length) {
    detail.append(node("p", `未通过的主指标：${missed.map(({metric}) => metric).join("、")}`));
  }
  for (const metric of metrics) {
    const row = node("article", null, "metric");
    const label = metric.primary ? metric.name : `${metric.name} / ${metric.metric}（子指标）`;
    row.append(node("strong", label), badge(metric.outcome),
      node("p", `评分 ${metric.score ?? "—"} · 阈值 ${metric.threshold ?? "—"}`, "muted"),
      node("p", metric.reason || "评估器未提供理由。", metric.reason ? "" : "muted"));
    detail.append(row);
  }
}

async function loadDetail(id, collection, button) {
  resetDetail("正在读取指标…");
  for (const item of document.querySelectorAll(".task")) item.setAttribute("aria-pressed", String(item === button));
  if (collection === "history") $("detail-title").scrollIntoView({block: "start"});
  const request = new AbortController();
  detailRequest = request;
  try {
    const data = await get(`/${collection}/${id}`, request.signal);
    if (data && !request.signal.aborted) renderDetail(data);
  } catch (error) {
    if (!request.signal.aborted) $("detail").replaceChildren(node("p", `无法读取指标（${error.message}）。`));
  }
}

$("login").addEventListener("submit", (event) => {
  event.preventDefault();
  token = $("token").value.trim();
  $("token").value = "";
  if (token) loadList();
});
$("logout").addEventListener("click", lock);
$("refresh").addEventListener("click", loadList);
for (const id of ["route", "outcome"]) $(id).addEventListener("change", () => { page = 0; loadList(); });
$("prev").addEventListener("click", () => { page -= 1; loadList(); });
$("next").addEventListener("click", () => { page += 1; loadList(); });
