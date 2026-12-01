"use strict";

const $ = (id) => document.getElementById(id);
const svg = "http://www.w3.org/2000/svg";
const statuses = { running: "진행 중", done: "완료", failed: "실패", waiting: "대기 중", unknown: "확인 중" };
const projects = new Map();
const cards = new Map();
const taskCards = new Map();
const edges = new Map();
let runs = new Map();
let selected = null;
let version = null;

function element(tag, className, parent) {
  const node = document.createElement(tag);
  node.className = className;
  parent.append(node);
  return node;
}

function text(node, value) {
  if (node.textContent !== value) node.textContent = value;
}

function attribute(node, name, value) {
  if (node.getAttribute(name) !== value) node.setAttribute(name, value);
}

function note(node, value) {
  node.hidden = !value;
  text(node, value || "");
}

function progress(node, run) {
  if (node instanceof HTMLProgressElement) {
    if (node.max !== Math.max(1, run.total)) node.max = Math.max(1, run.total);
    if (node.value !== run.done) node.value = run.done;
  } else {
    const width = run.total ? (run.done / run.total * 100) + "%" : "0%";
    if (node.style.width !== width) node.style.width = width;
  }
}

function updateList() {
  for (const [id, card] of cards) {
    if (!runs.has(id)) {
      card.button.remove();
      cards.delete(id);
    }
  }
  const shown = new Set();
  for (const run of runs.values()) {
    shown.add(run.projectKey);
    if (!projects.has(run.projectKey)) {
      const section = element("section", "project", $("projects"));
      const heading = element("h2", "project-name", section);
      text(heading, run.project);
      projects.set(run.projectKey, { section, heading, list: element("div", "run-list", section) });
    }
    const project = projects.get(run.projectKey);
    text(project.heading, run.project);
    if (!cards.has(run.id)) {
      const button = element("button", "run-card", project.list);
      button.type = "button";
      button.addEventListener("click", () => selectRun(run.id));
      const title = element("span", "run-title", button);
      const count = element("span", "run-count", button);
      const bar = element("span", "progress-fill", element("span", "progress-track", button));
      const reason = element("span", "run-card-reason", button);
      cards.set(run.id, { button, title, count, bar, reason });
    }
    const { button, title, count, bar, reason } = cards.get(run.id);
    if (button.parentElement !== project.list) project.list.append(button);
    attribute(button, "data-state", run.state);
    attribute(button, "aria-current", String(run.id === selected));
    text(title, run.title);
    text(count, statuses[run.state] + " · " + run.done + " / " + run.total + " 완료");
    progress(bar, run);
    note(reason, run.reason);
  }
  for (const [key, project] of projects) {
    if (!shown.has(key)) {
      project.section.remove();
      projects.delete(key);
    }
  }
}

function clearGraph() {
  for (const card of taskCards.values()) card.node.remove();
  for (const edge of edges.values()) edge.remove();
  taskCards.clear();
  edges.clear();
}

function drawGraph(tasks) {
  const valid = new Map(tasks.map(task => [task.id, task]));
  const rows = new Map();
  for (const [id, card] of taskCards) {
    const task = valid.get(id);
    if (!task || task.level !== card.level) {
      card.node.remove();
      taskCards.delete(id);
    } else {
      if (!rows.has(card.level)) rows.set(card.level, new Set());
      rows.get(card.level).add(card.row);
    }
  }

  let width = 0;
  let height = 0;
  const wantedEdges = new Set();
  for (const task of tasks) {
    if (!taskCards.has(task.id)) {
      if (!rows.has(task.level)) rows.set(task.level, new Set());
      const occupied = rows.get(task.level);
      let row = 0;
      while (occupied.has(row)) row += 1;
      occupied.add(row);
      const node = element("article", "task-node", $("graph-nodes"));
      const x = 28 + 282 * task.level;
      const y = 28 + 128 * row;
      node.style.left = x + "px";
      node.style.top = y + "px";
      const title = element("h3", "task-title", node);
      const state = element("span", "task-state", node);
      const reason = element("p", "task-reason", node);
      taskCards.set(task.id, { node, state, title, reason, row, level: task.level, x, y });
    }
    const card = taskCards.get(task.id);
    attribute(card.node, "data-state", task.state);
    text(card.state, statuses[task.state]);
    text(card.title, task.title);
    attribute(card.title, "title", task.title);
    note(card.reason, task.reason);
    width = Math.max(width, card.x + 248);
    height = Math.max(height, card.y + 126);

    for (const parent of task.parents) {
      const from = taskCards.get(parent);
      if (!from) continue;
      const key = JSON.stringify([parent, task.id]);
      wantedEdges.add(key);
      if (!edges.has(key)) {
        const edge = document.createElementNS(svg, "path");
        edge.setAttribute("class", "graph-edge");
        edge.setAttribute("marker-end", "url(#arrow)");
        $("graph-edges").append(edge);
        edges.set(key, edge);
      }
      const edge = edges.get(key);
      const x = from.x + 220;
      const y = from.y + 49;
      const toX = card.x - 7;
      const toY = card.y + 49;
      const mid = (x + toX) / 2;
      attribute(edge, "d", `M ${x} ${y} C ${mid} ${y}, ${mid} ${toY}, ${toX} ${toY}`);
      edge.classList.toggle("is-done", valid.get(parent).state === "done");
      edge.classList.toggle("is-blocked", valid.get(parent).state === "failed");
    }
  }
  for (const [id, edge] of edges) {
    if (!wantedEdges.has(id)) {
      edge.remove();
      edges.delete(id);
    }
  }
  const graph = $("graph-board");
  if (graph.style.width !== width + "px") graph.style.width = width + "px";
  if (graph.style.height !== height + "px") graph.style.height = height + "px";
  attribute($("graph-edges"), "viewBox", `0 0 ${width || 1} ${height || 1}`);
  $("graph-viewport").hidden = tasks.length === 0;
}

function selectRun(id) {
  if (id !== selected) {
    selected = id;
    clearGraph();
    $("graph-viewport").scrollTo(0, 0);
  }
  updateList();
  const run = runs.get(id);
  $("workspace").hidden = !run;
  $("empty").hidden = !!run;
  if (!run) return;
  text($("run-title"), run.title);
  text($("run-state"), statuses[run.state]);
  attribute($("run-state"), "data-state", run.state);
  text($("run-count"), run.done + " / " + run.total + " 완료");
  progress($("run-progress"), run);
  note($("run-reason"), run.reason);
  drawGraph(run.nodes);
}

window.graphDashboard = (nextVersion, state) => {
  note($("notice"), state.warning || "");
  if (nextVersion === version) return;
  version = nextVersion;
  runs = new Map(state.runs.map(run => [run.id, run]));
  const first = state.runs.find(run => run.state === "running") || state.runs[0];
  selectRun(runs.has(selected) ? selected : first?.id ?? null);
};

function poll() {
  const loader = document.createElement("script");
  loader.src = "dashboard-data.js?" + Date.now();
  const next = () => {
    loader.remove();
    window.setTimeout(poll, 250);
  };
  loader.onload = next;
  loader.onerror = () => {
    note($("notice"), "화면을 갱신할 수 없습니다.");
    next();
  };
  document.head.append(loader);
}
poll();
