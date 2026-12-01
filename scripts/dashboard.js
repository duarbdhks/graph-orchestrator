"use strict";

const $ = (id) => document.getElementById(id);
const svg = "http://www.w3.org/2000/svg";
const statuses = {
  running: "진행 중", done: "완료", failed: "실패",
  waiting: "대기 중", assigned: "배정됨", blocked: "조건 대기", unknown: "상태 미확인",
};
const projects = new Map();
const cards = new Map();
const exits = new Map();
const taskCards = new Map();
const listCards = new Map();
const viewport = $("graph-viewport");
const board = $("graph-board");
const canvas = $("graph-size");
const signals = $("graph-signals");
const preview = $("task-preview");
const nodeWidth = 216;
const nodeHeight = 72;
const columnStep = 268;
const rowStep = 83;
const padding = 18;
const reducedMotion = window.matchMedia("(prefers-reduced-motion: reduce)");
let runs = new Map();
let selected = null;
let tasksById = new Map();
let selectedTask = null;
let topology = null;
let edges = [];
let width = 0;
let height = 0;
let zoom = null;
let scale = 1;
let listView = false;
let version = null;
let live = true;
let pollDelay = 1000;
let pollTimer;
let reading = false;
let lastPulse = -Infinity;
let previewTarget = null;
let previewTimer;
let detailLinksKey = "";

board.style.setProperty("--node-width", nodeWidth + "px");
board.style.setProperty("--node-height", nodeHeight + "px");

function element(tag, className, parent) {
  const node = document.createElement(tag);
  node.className = className;
  parent.append(node);
  return node;
}

function text(node, value) {
  if (node.textContent === value) return false;
  node.textContent = value;
  return true;
}

function attribute(node, name, value) {
  if (node.getAttribute(name) !== value) node.setAttribute(name, value);
}

function hide(node, hidden) {
  if (node.hidden !== hidden) node.hidden = hidden;
}

function note(node, value) {
  hide(node, !value);
  text(node, value || "");
}

function tone(item) {
  return item.state === "waiting" && item.reason ? "blocked" : item.state;
}

function play(node, frames, duration, delay = 0) {
  if (reducedMotion.matches || document.hidden || node.closest("[hidden]")) return null;
  return node.animate(frames, { duration, delay, easing: "cubic-bezier(.2,.75,.25,1)", fill: "backwards" });
}

function reveal(node, delay = 0) {
  play(node, [{ opacity: 0, translate: "0 7px" }, { opacity: 1, translate: "0 0" }], 260, delay);
}

function retract(node) {
  for (const [child, stop] of exits) {
    if (node.contains(child)) stop();
  }
  if (exits.size >= 4 || reducedMotion.matches || document.hidden) {
    node.remove();
    return;
  }
  const style = getComputedStyle(node);
  const expanded = {
    blockSize: node.getBoundingClientRect().height + "px",
    marginBlockEnd: style.marginBlockEnd,
    paddingBlockStart: style.paddingBlockStart,
    paddingBlockEnd: style.paddingBlockEnd,
    borderBlockStartWidth: style.borderBlockStartWidth,
    borderBlockEndWidth: style.borderBlockEndWidth,
  };
  node.inert = true;
  const motion = play(node, [
    { ...expanded, opacity: 1, translate: "0 0" },
    { ...expanded, opacity: .65, translate: "-8px 0", offset: .66 },
    { blockSize: "0px", marginBlockEnd: "0px", paddingBlockStart: "0px", paddingBlockEnd: "0px",
      borderBlockStartWidth: "0px", borderBlockEndWidth: "0px", opacity: 0, translate: "-16px 0" },
  ], 260);
  if (!motion) {
    node.remove();
    return;
  }
  const remove = () => {
    exits.delete(node);
    node.remove();
  };
  exits.set(node, () => {
    motion.cancel();
    remove();
  });
  motion.finished.then(remove, remove);
}

function sendSignal(edge, delivered = false, delay = 0) {
  if (listView || reducedMotion.matches || document.hidden || signals.childElementCount >= 10) return;
  const packet = element("span", delivered ? "graph-signal is-delivered" : "graph-signal", signals);
  packet.style.offsetPath = "path(" + JSON.stringify(edge.path.getAttribute("d")) + ")";
  const motion = packet.animate([
    { offsetDistance: "0%", opacity: 0 },
    { offsetDistance: "12%", opacity: 1 },
    { offsetDistance: "87%", opacity: 1 },
    { offsetDistance: "100%", opacity: 0 },
  ], { duration: 820, delay, easing: "linear", fill: "backwards" });
  motion.finished.then(() => packet.remove(), () => packet.remove());
}

function pulseActiveEdges() {
  if (!live || listView || document.hidden || reducedMotion.matches || performance.now() - lastPulse < 2400) return;
  const active = edges.filter(({ path }) => path.classList.contains("is-live")).slice(0, 4);
  if (!active.length) return;
  lastPulse = performance.now();
  active.forEach((edge, index) => sendSignal(edge, false, index * 95));
}

function progress(node, run) {
  const transform = "scaleX(" + (run.total ? run.done / run.total : 0) + ")";
  if (node.style.transform !== transform) node.style.transform = transform;
}

function updateList() {
  const shown = new Set();
  for (const run of runs.values()) {
    shown.add(run.projectKey);
    if (!projects.has(run.projectKey) || !cards.has(run.id)) {
      for (const stop of exits.values()) stop();
    }
    if (!projects.has(run.projectKey)) {
      const section = element("section", "project", $("projects"));
      const heading = element("h2", "project-name", section);
      projects.set(run.projectKey, { section, heading, list: element("div", "run-list", section) });
    }
    const project = projects.get(run.projectKey);
    text(project.heading, run.project);
    if (!cards.has(run.id)) {
      const button = element("button", "run-card", project.list);
      button.type = "button";
      button.addEventListener("click", () => {
        if (cards.get(run.id)?.button === button) selectRun(run.id);
      });
      const title = element("span", "run-title", button);
      const count = element("span", "run-count", button);
      const bar = element("span", "progress-fill", element("span", "progress-track", button));
      const reason = element("span", "run-card-reason", button);
      cards.set(run.id, { button, title, count, bar, reason });
    }
    const { button, title, count, bar, reason } = cards.get(run.id);
    if (button.parentElement !== project.list) project.list.append(button);
    attribute(button, "data-state", tone(run));
    attribute(button, "aria-current", String(run.id === selected));
    text(title, run.title);
    text(count, statuses[tone(run)] + " · " + run.done + " / " + run.total + " 완료");
    progress(bar, run);
    note(reason, run.reason);
  }
  const departingLists = new Set();
  for (const [key, project] of projects) {
    if (!shown.has(key)) {
      projects.delete(key);
      departingLists.add(project.list);
      retract(project.section);
    }
  }
  for (const [id, card] of cards) {
    if (!runs.has(id)) {
      cards.delete(id);
      if (!departingLists.has(card.button.parentElement)) retract(card.button);
    }
  }
}

function closeTaskPreview() {
  window.clearTimeout(previewTimer);
  previewTarget?.node.removeAttribute("aria-describedby");
  previewTarget = null;
  hide(preview, true);
}

function drawTaskPreview() {
  if (!previewTarget) return;
  const { id, node } = previewTarget;
  const task = tasksById.get(id);
  if (!task || !node.isConnected) {
    closeTaskPreview();
    return;
  }
  const state = tone(task);
  attribute(preview, "data-state", state);
  text($("task-preview-title"), task.title);
  text($("task-preview-state"), statuses[state]);
  note($("task-preview-reason"), task.reason);
  hide(preview, false);
  const bounds = node.getBoundingClientRect();
  const left = Math.min(bounds.left, document.documentElement.clientWidth - preview.offsetWidth - 10);
  const above = bounds.top - preview.offsetHeight - 8;
  const below = Math.min(bounds.bottom + 8, innerHeight - preview.offsetHeight - 10);
  preview.style.left = Math.max(10, left) + "px";
  preview.style.top = Math.max(10, above >= 10 ? above : below) + "px";
}

function openTaskPreview(id, node) {
  if (previewTarget?.node !== node) closeTaskPreview();
  window.clearTimeout(previewTimer);
  previewTarget = { id, node };
  node.setAttribute("aria-describedby", "task-preview");
  drawTaskPreview();
}

function leaveTaskPreview() {
  window.clearTimeout(previewTimer);
  previewTimer = window.setTimeout(() => {
    if (!previewTarget?.node.matches(":hover, :focus-visible") && !preview.matches(":hover")) closeTaskPreview();
  }, 130);
}

function taskButton(container, className, id, isList = false) {
  const node = element("button", className, container);
  node.type = "button";
  node.setAttribute("aria-controls", "task-detail");
  node.addEventListener("click", () => selectTask(id));
  const title = element("span", "task-title", node);
  const state = element("span", "task-state", node);
  const reason = isList ? element("span", "task-list-reason", node) : null;
  if (!isList) {
    node.addEventListener("pointerenter", (event) => {
      if (event.pointerType !== "touch") openTaskPreview(id, node);
    });
    node.addEventListener("focus", () => {
      if (node.matches(":focus-visible")) openTaskPreview(id, node);
    });
    node.addEventListener("pointerleave", leaveTaskPreview);
    node.addEventListener("blur", leaveTaskPreview);
  }
  return { node, title, state, reason };
}

function paintTask(id, card) {
  const task = tasksById.get(id);
  const state = tone(task);
  const previous = card.node.dataset.state;
  attribute(card.node, "data-state", state);
  text(card.title, task.title);
  text(card.state, statuses[state]);
  if (card.reason) note(card.reason, task.reason);
  attribute(card.node, "aria-pressed", String(id === selectedTask));

  if (previous && previous !== state && tasksById.size <= 60) {
    play(card.state, [{ scale: ".84", opacity: .5 }, { scale: "1", opacity: 1 }], 260);
    if (state === "done") {
      const sweep = element("span", "completion-sweep", card.node);
      sweep.setAttribute("aria-hidden", "true");
      const motion = play(sweep, [{ translate: "-110% 0", opacity: 0 },
        { opacity: .85, offset: .4 }, { translate: "110% 0", opacity: 0 }], 610);
      if (motion) motion.finished.then(() => sweep.remove(), () => sweep.remove());
      else sweep.remove();
      if (!card.reason) {
        edges.filter((edge) => edge.from === id).slice(0, 6).forEach((edge, index) => {
          sendSignal(edge, true, index * 70);
        });
      }
    }
  }
}

function paintEdges() {
  for (const { path, from, to } of edges) {
    const connected = from === selectedTask || to === selectedTask;
    const state = tasksById.get(from).state;
    const destination = tasksById.get(to).state;
    path.classList.toggle("is-connected", connected);
    path.classList.toggle("is-muted", selectedTask !== null && !connected);
    path.classList.toggle("is-done", state === "done");
    path.classList.toggle("is-live", state === "done" && (destination === "running" || destination === "assigned"));
    path.classList.toggle("is-blocked", state === "failed");
  }
}

function showTaskLinks(task) {
  const parents = task.parents.map((id) => tasksById.get(id)).filter(Boolean);
  const links = task.links || [];
  const key = JSON.stringify([parents.map(({ id, title }) => [id, title]), links]);
  if (key === detailLinksKey) return;
  detailLinksKey = key;

  const parentNames = $("task-detail-parent-names");
  parentNames.replaceChildren();
  hide($("task-detail-parents"), parents.length === 0);
  for (const { id, title } of parents) {
    const button = element("button", "detail-link", parentNames);
    button.type = "button";
    button.textContent = title;
    button.addEventListener("click", () => {
      const node = (listView ? listCards : taskCards).get(id)?.node;
      if (!node) return;
      selectTask(id, false);
      node.focus({ preventScroll: true });
      node.scrollIntoView({ block: "nearest", inline: "nearest" });
    });
  }

  const results = $("task-detail-result-links");
  results.replaceChildren();
  hide($("task-detail-results"), links.length === 0);
  for (const { url, label } of links) {
    const link = element("a", "detail-link", results);
    link.href = url;
    link.target = "_blank";
    link.rel = "noopener noreferrer";
    link.textContent = label;
  }
}

function showTask(scroll = false) {
  const task = tasksById.get(selectedTask);
  const detail = $("task-detail");
  hide(detail, !task);
  if (!task) return;

  attribute(detail, "data-state", tone(task));
  text($("task-detail-title"), task.title);
  text($("task-detail-state"), statuses[tone(task)]);
  note($("task-detail-reason"), task.reason);
  showTaskLinks(task);
  if (scroll) {
    detail.scrollIntoView({ block: "nearest" });
    reveal(detail);
  }
}

function selectTask(id, scroll = true) {
  closeTaskPreview();
  selectedTask = id;
  for (const [key, card] of [...taskCards, ...listCards]) {
    attribute(card.node, "aria-pressed", String(key === id));
  }
  paintEdges();
  showTask(scroll);
  edges.filter((edge) => edge.from === id || edge.to === id).slice(0, 6).forEach((edge, index) => {
    sendSignal(edge, false, index * 65);
  });
}

function rowFor(task, occupied) {
  const parents = task.parents.map((id) => taskCards.get(id)?.row)
    .filter(Number.isInteger).sort((a, b) => a - b);
  if (!parents.length) {
    let row = 0;
    while (occupied.has(row)) row += 1;
    return row;
  }
  const middle = Math.floor(parents.length / 2);
  const preferred = parents.length % 2 ? parents[middle] : Math.round((parents[middle - 1] + parents[middle]) / 2);
  for (let offset = 0; ; offset += 1) {
    if (!occupied.has(preferred + offset)) return preferred + offset;
    if (preferred > offset && !occupied.has(preferred - offset)) return preferred - offset;
  }
}

function wireGraph() {
  signals.replaceChildren();
  for (const edge of edges) edge.path.remove();
  edges = [];
  let rail = 0;
  for (const task of tasksById.values()) {
    const to = taskCards.get(task.id);
    const parents = task.parents.map((id) => taskCards.get(id)).filter(Boolean).sort((a, b) => a.row - b.row);
    const incomingSpan = Math.min(40, (parents.length - 1) * 7);
    parents.forEach((from, index) => {
      const startX = from.x + nodeWidth;
      const startY = from.y + nodeHeight / 2;
      const endX = to.x - 4;
      const endY = to.y + nodeHeight / 2
        + (parents.length < 2 ? 0 : incomingSpan * (index / (parents.length - 1) - .5));
      const middle = (startX + endX) / 2;
      const path = document.createElementNS(svg, "path");
      path.setAttribute("class", "graph-edge");
      path.setAttribute("marker-end", "url(#arrow)");
      path.setAttribute("d", to.level - from.level < 2
        ? ["M", startX, startY, "C", middle, startY, middle, endY, endX, endY].join(" ")
        : ["M", startX, startY, "H", startX + 18, "V", 8 + 5 * rail++, "H", endX - 16, "V", endY, "H", endX].join(" "));
      $("graph-edges").append(path);
      edges.push({ path, from: from.id, to: task.id });
    });
  }
}

function fitScale() {
  return Math.min(1, viewport.clientWidth / width, viewport.clientHeight / height);
}

function applyZoom(center = false) {
  if (listView || !width || !height || !viewport.clientWidth || !viewport.clientHeight) return;
  const x = (viewport.scrollLeft - canvas.offsetLeft + viewport.clientWidth / 2) / scale;
  const y = (viewport.scrollTop + viewport.clientHeight / 2) / scale;
  scale = zoom ?? fitScale();
  canvas.style.width = Math.max(1, Math.floor(width * scale)) + "px";
  canvas.style.height = Math.max(1, Math.floor(height * scale)) + "px";
  board.style.transform = "scale(" + scale + ")";
  $("zoom-out").disabled = scale <= fitScale() + .001;
  $("zoom-in").disabled = scale >= 1.75;
  if (center) {
    viewport.scrollTo(x * scale + canvas.offsetLeft - viewport.clientWidth / 2,
      y * scale - viewport.clientHeight / 2);
  }
}

function changeZoom(delta) {
  const next = Math.max(fitScale(), Math.min(1.75, scale * delta));
  zoom = next === fitScale() ? null : next;
  applyZoom(true);
}

function layoutGraph(animate) {
  const occupied = new Map();
  const born = [];
  let skipped = 0;
  for (const task of tasksById.values()) {
    if (!occupied.has(task.level)) occupied.set(task.level, new Set());
    skipped += task.parents.filter((id) => task.level - tasksById.get(id).level > 1).length;
  }
  const top = padding + Math.max(0, skipped - 1) * 5;
  for (const [id, card] of taskCards) {
    const task = tasksById.get(id);
    if (!task) {
      card.node.remove();
      taskCards.delete(id);
    } else if (task.level === card.level) {
      occupied.get(card.level).add(card.row);
    }
  }

  width = 0;
  height = 0;
  for (const task of tasksById.values()) {
    if (!taskCards.has(task.id)) {
      const card = taskButton($("graph-nodes"), "task-node", task.id);
      card.id = task.id;
      taskCards.set(task.id, card);
      born.push(card.node);
    }
    const card = taskCards.get(task.id);
    if (card.level !== task.level) {
      const rows = occupied.get(task.level);
      card.row = rowFor(task, rows);
      rows.add(card.row);
      card.level = task.level;
      card.x = padding + columnStep * card.level;
      card.node.style.left = card.x + "px";
    }
    card.y = top + rowStep * card.row;
    card.node.style.top = card.y + "px";
    width = Math.max(width, card.x + nodeWidth + padding);
    height = Math.max(height, card.y + nodeHeight + padding);
  }

  board.style.width = width + "px";
  board.style.height = height + "px";
  attribute($("graph-edges"), "viewBox", ["0", "0", width || 1, height || 1].join(" "));
  wireGraph();
  applyZoom();
  if (animate && born.length && tasksById.size <= 60) {
    born.forEach((node, index) => reveal(node, Math.min(index, 15) * 19));
    play($("graph-edges"), [{ opacity: 0 }, { opacity: 1 }], 400, 110);
  }
}

function updateTaskList() {
  for (const [id, card] of listCards) {
    if (!tasksById.has(id)) {
      card.node.parentElement.remove();
      listCards.delete(id);
    }
  }
  for (const task of tasksById.values()) {
    if (!listCards.has(task.id)) {
      const entry = element("li", "", $("task-list"));
      listCards.set(task.id, taskButton(entry, "task-list-row", task.id, true));
    }
    paintTask(task.id, listCards.get(task.id));
  }
}

function resetGraph() {
  closeTaskPreview();
  selectedTask = null;
  topology = null;
  zoom = null;
  lastPulse = -Infinity;
  viewport.scrollTo(0, 0);
  $("graph-nodes").replaceChildren();
  $("task-list").replaceChildren();
  taskCards.clear();
  listCards.clear();
}

function showProgress(run) {
  const counter = $("run-progress");
  if (counter.max !== Math.max(1, run.total)) counter.max = Math.max(1, run.total);
  if (counter.value !== run.done) counter.value = run.done;
  progress($("run-progress-fill"), run);
  if (text($("run-count"), run.done + " / " + run.total + " 완료")) {
    play($("run-count"), [{ opacity: .5 }, { opacity: 1 }], 300);
  }
  const counts = { running: 0, assigned: 0, waiting: 0, failed: 0, unknown: 0 };
  for (const task of run.nodes) {
    if (Object.hasOwn(counts, task.state)) counts[task.state] += 1;
  }
  const breakdown = Object.keys(counts).filter((state) => counts[state] > 0).map((state) =>
    counts[state] + " " + ({ running: "진행", assigned: "배정", waiting: "대기" }[state] || statuses[state]));
  const words = breakdown.join(" · ");
  text($("run-breakdown"), words);
  attribute($("run-breakdown"), "title", words);
}

function selectRun(id) {
  const changed = id !== selected;
  const removed = changed && selected !== null && !runs.has(selected);
  if (changed) {
    selected = id;
    resetGraph();
  }
  updateList();
  const run = runs.get(id);
  const workspace = $("workspace");
  const empty = $("empty");
  hide(workspace, !run);
  hide(empty, !!run);
  if (!run) {
    if (removed) {
      tasksById.clear();
      wireGraph();
      if ($("notice").hidden) reveal(empty);
    }
    return;
  }

  text($("run-title"), run.title);
  text($("run-state"), statuses[tone(run)]);
  attribute($("run-state"), "data-state", tone(run));
  note($("run-reason"), run.reason);
  attribute($("run-reason"), "title", run.reason || "");
  showProgress(run);
  hide($("graph-panel"), !run.nodes.length);
  tasksById = new Map(run.nodes.map((task) => [task.id, task]));
  if (!tasksById.has(selectedTask)) selectedTask = null;
  const geometry = JSON.stringify(run.nodes.map((task) => [task.id, task.level, task.parents]));
  if (geometry !== topology) {
    topology = geometry;
    layoutGraph(!removed);
  }
  for (const [key, card] of taskCards) paintTask(key, card);
  if (listView) updateTaskList();
  paintEdges();
  showTask();
  drawTaskPreview();
  if (changed) reveal(removed ? workspace : workspace.querySelector(".run-summary"));
}

$("view-switch").addEventListener("click", () => {
  closeTaskPreview();
  listView = !listView;
  hide(viewport, listView);
  hide($("zoom-controls"), listView);
  hide($("task-list"), !listView);
  text($("view-switch"), listView ? "작업 흐름" : "작업 목록");
  if (listView) {
    updateTaskList();
    reveal($("task-list"));
  } else {
    applyZoom();
    play(board, [{ opacity: .35 }, { opacity: 1 }], 230);
  }
});
$("zoom-fit").addEventListener("click", () => {
  zoom = null;
  applyZoom();
  viewport.scrollTo(0, 0);
  play(board, [{ opacity: .45 }, { opacity: 1 }], 210);
});
$("zoom-in").addEventListener("click", () => changeZoom(1.25));
$("zoom-out").addEventListener("click", () => changeZoom(.8));
new ResizeObserver(() => applyZoom()).observe(viewport);
preview.addEventListener("pointerenter", () => window.clearTimeout(previewTimer));
preview.addEventListener("pointerleave", leaveTaskPreview);
window.addEventListener("scroll", (event) => {
  if (event.target !== preview) closeTaskPreview();
}, { capture: true, passive: true });
window.addEventListener("resize", closeTaskPreview);
document.addEventListener("keydown", (event) => {
  if (event.key === "Escape" && previewTarget) closeTaskPreview();
});

window.graphDashboard = (nextVersion, state) => {
  live = state.live !== false;
  document.documentElement.classList.toggle("live-motion", live && !document.hidden);
  note($("notice"), state.warning || "");
  if (nextVersion === version) {
    pulseActiveEdges();
    return;
  }
  version = nextVersion;
  runs = new Map(state.runs.map((run) => [run.id, run]));
  const active = state.runs.find((run) => ["running", "waiting", "assigned"].includes(run.state)
    || run.nodes.some((task) => task.state === "running"));
  pollDelay = active ? 500 : 1000;
  const first = state.runs.find((run) => run.state === "running") || active || state.runs[0];
  const focused = document.activeElement;
  const hadFocus = $("projects").contains(focused) || $("workspace").contains(focused);
  selectRun(runs.has(selected) ? selected : first?.id ?? null);
  if (hadFocus) {
    if (!focused.isConnected || focused.closest("[hidden], [inert]") || focused.matches(":disabled")) {
      (cards.get(selected)?.button ?? $("project-heading")).focus();
    } else if (document.activeElement !== focused) {
      focused.focus({ preventScroll: true });
    }
  }
  pulseActiveEdges();
};

function poll() {
  if (!live || document.hidden || reading) return;
  reading = true;
  const loader = document.createElement("script");
  loader.src = "dashboard-data.js?" + Date.now();
  function next(delay) {
    loader.remove();
    reading = false;
    if (live && !document.hidden) pollTimer = window.setTimeout(poll, delay);
  }
  loader.onload = () => next(pollDelay);
  loader.onerror = () => {
    note($("notice"), "화면을 갱신할 수 없습니다.");
    next(2000);
  };
  document.head.append(loader);
}

document.addEventListener("visibilitychange", () => {
  window.clearTimeout(pollTimer);
  if (document.hidden) closeTaskPreview();
  document.documentElement.classList.toggle("live-motion", live && !document.hidden);
  if (document.hidden) document.getAnimations().forEach((motion) => motion.cancel());
  if (!document.hidden) poll();
});
reducedMotion.addEventListener("change", () => {
  if (reducedMotion.matches) document.getAnimations().forEach((motion) => motion.cancel());
});
poll();
