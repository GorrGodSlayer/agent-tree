import { clockTime, compactNumber, duration, element, setText } from "./common.js";
import { describeUsage, renderCharts, renderMeters } from "./usage.js";

const POLL_MS = 2000;
const POLL_HIDDEN_MS = 8000;
const QUIET_AFTER_SECONDS = 600;
const SYSTEMS = { linux: "Linux", darwin: "macOS", win32: "Windows" };
const STATUS_LABELS = {
  working: "Working",
  needs_you: "Needs you",
  idle: "Idle",
  done: "Finished",
  ended: "Closed",
};
const ENTRY_POINTS = { cli: "Terminal", "claude-desktop": "Desktop app", "claude-vscode": "VS Code" };

const narrowScreen = matchMedia("(max-width: 860px)");
const rows = new Map();
const collapsed = new Set(readPreference("collapsed") || []);

let machines = [];
let receivedAt = 0;
let selectedKey = null;
let focusKey = null;
let logSignature = "";
let waitingCount = 0;
let pollTimer;

const byId = (id) => document.getElementById(id);

// Helpers

function readPreference(name) {
  try {
    return JSON.parse(localStorage.getItem(name));
  } catch {
    return null;
  }
}

function savePreference(name, value) {
  try {
    localStorage.setItem(name, JSON.stringify(value));
  } catch {
    // Storage can be blocked. The page works without it.
  }
}

function modelName(id) {
  const match = /^claude-([a-z]+)-(\d+)(?:-(\d{1,2}))?(?:-|$)/.exec(id || "");
  if (!match) return id || "";
  const [, family, major, minor] = match;
  const version = minor ? `${major}.${minor}` : major;
  return `${family[0].toUpperCase()}${family.slice(1)} ${version}`;
}

function shortPath(path) {
  const parts = (path || "").split(/[\\/]/).filter(Boolean);
  return parts.length > 3 ? `…/${parts.slice(-2).join("/")}` : path;
}

// Ages use the reporting machine's own clock, which may differ from this one.
function age(machine, timestamp) {
  if (!timestamp) return 0;
  return machine.now - timestamp + (Date.now() - receivedAt) / 1000;
}

const childrenOf = (node) => node.children || [];
const isAgent = (node) => Boolean(node.doing);
const isMachine = (node) => node.kind === "machine";
const isActive = (node) => node.status === "working" || node.status === "needs_you";
const isFinished = (node) => node.status === "done" || node.status === "ended";
const isLive = (node) => isActive(node) || childrenOf(node).some(isLive);
const keyOf = (machine, node) => `${machine.id}|${node.id}`;

function machineNode(machine) {
  return {
    id: "machine",
    kind: "machine",
    name: machine.name,
    status: machine.online ? "online" : "offline",
    children: [...machine.claude, ...machine.models],
  };
}

function describe(node, machine) {
  if (node.kind === "machine") {
    if (!machine.online) return `Not reporting. Last heard from ${duration(machine.silent)} ago`;
    return node.children.length ? "" : "Nothing running. Claude Code sessions on this machine appear here";
  }
  if (node.kind === "server") {
    if (!node.children.length) return "No model loaded";
    return node.recorded ? "" : "Loaded models only. Use --proxy to see conversations";
  }
  return node.detail || "";
}

function walk(visit) {
  const step = (machine, node, parents) => {
    visit(machine, node, parents);
    for (const child of childrenOf(node)) step(machine, child, [...parents, node]);
  };
  for (const machine of machines) step(machine, machineNode(machine), []);
}

function findNode(key) {
  let found = null;
  walk((machine, node, parents) => {
    if (keyOf(machine, node) === key) found = { machine, node, parents };
  });
  return found;
}

// Tree

function createRow(key) {
  const item = element("li");
  item.setAttribute("role", "treeitem");
  item.dataset.key = key;

  const fold = element("button", "fold");
  fold.type = "button";
  fold.tabIndex = -1;
  fold.setAttribute("aria-hidden", "true");

  const mark = element("span", "mark");
  const name = element("span", "name");
  const badge = element("span", "badge", "Needs you");
  const note = element("span", "note");
  const nameLine = element("div", "name-line");
  nameLine.append(mark, name, badge, note);

  const step = element("div", "step");
  const doing = element("div", "doing");
  const meters = element("div", "meters");
  const body = element("div", "body");
  body.append(nameLine, step, doing, meters);

  const model = element("span", "model");
  const tokens = element("span", "tokens");
  const time = element("span", "time");
  const row = element("div", "row");
  row.append(fold, body, model, tokens, time);

  const group = element("ul");
  group.setAttribute("role", "group");
  item.append(row, group);
  return { item, mark, name, badge, note, step, doing, meters, model, tokens, time, group };
}

function placeRows(list, keys) {
  keys.forEach((key, index) => {
    const { item } = rows.get(key);
    if (list.children[index] !== item) list.insertBefore(item, list.children[index] || null);
  });
  while (list.children.length > keys.length) list.lastChild.remove();
}

function renderActivity(row, node, machine) {
  const activity = isAgent(node) ? node.doing : { tool: "", text: describe(node, machine), also: 0 };
  const more = activity.also ? ` (and ${activity.also} more)` : "";
  const signature = `${activity.tool}\n${activity.text}${more}`;
  if (row.signature === signature) return;

  row.doing.classList.remove("changed");
  if (row.signature !== undefined && node.status === "working") {
    void row.doing.offsetWidth; // restarts the animation
    row.doing.classList.add("changed");
  }
  row.signature = signature;
  row.doing.replaceChildren();
  if (activity.tool) row.doing.append(element("code", "", activity.tool), " ");
  row.doing.append(activity.text + more);
  row.doing.hidden = !activity.tool && !activity.text;
}

function rowNote(node, machine, hiddenCount) {
  const notes = [];
  if (node.kind === "machine") notes.push(SYSTEMS[machine.os] || machine.os);
  if (hiddenCount) notes.push(`${hiddenCount} finished`);
  return notes.filter(Boolean).join(", ");
}

function rowClasses(node, isLeaf) {
  const kinds = { machine: "machine", server: "server", model: "model-node" };
  const classes = [kinds[node.kind] || "agent"];
  if (node.status === "offline") classes.push("offline");
  if (isLeaf) classes.push("leaf");
  return classes.join(" ");
}

function renderNode(machine, node, seen) {
  const key = keyOf(machine, node);
  seen.add(key);
  if (!rows.has(key)) rows.set(key, createRow(key));
  const row = rows.get(key);
  row.node = node;
  row.machine = machine;

  const showFinished = byId("show-finished").checked;
  const visible = childrenOf(node).filter((child) => showFinished || !isFinished(child) || isLive(child));
  const isLeaf = visible.length === 0;
  const isOpen = !isLeaf && !collapsed.has(key);

  row.item.className = rowClasses(node, isLeaf);
  if (isLeaf) row.item.removeAttribute("aria-expanded");
  else row.item.setAttribute("aria-expanded", isOpen);
  row.item.setAttribute("aria-selected", key === selectedKey);

  row.mark.className = `mark ${node.status}`;
  row.mark.hidden = node.kind === "server" || node.kind === "model";
  setText(row.name, node.name);
  row.name.title = node.name;
  row.badge.hidden = node.status !== "needs_you";
  setText(row.note, rowNote(node, machine, childrenOf(node).length - visible.length));

  row.step.hidden = !(node.step && isActive(node));
  if (node.step) setText(row.step, `Step ${node.step.n} of ${node.step.of}: ${node.step.text}`);
  renderActivity(row, node, machine);
  const usage = isMachine(node) ? machine.resources : null;
  renderMeters(row.meters, usage);

  const isConversation = node.kind === "conversation";
  setText(row.model, isAgent(node) && !isConversation ? modelName(node.model) : "");
  row.model.title = row.model.textContent;
  setText(row.tokens, node.out ? compactNumber(node.out) : "");
  renderTime(row);

  const status = STATUS_LABELS[node.status];
  const label = [node.name, isAgent(node) && status, row.doing.textContent, describeUsage(usage)];
  row.item.setAttribute("aria-label", label.filter(Boolean).join(", "));

  const childKeys = isOpen ? visible.map((child) => renderNode(machine, child, seen)) : [];
  row.group.hidden = !isOpen;
  placeRows(row.group, childKeys);
  if (isOpen) renderRails(childKeys, visible);
  return key;
}

function renderRails(keys, nodes) {
  let liveBelow = false;
  for (let i = keys.length - 1; i >= 0; i--) {
    const { classList } = rows.get(keys[i]).item;
    const live = isLive(nodes[i]);
    classList.toggle("live", live);
    classList.toggle("live-below", liveBelow);
    liveBelow = liveBelow || live;
  }
}

function renderTime(row) {
  const { node, machine, time } = row;
  if (!isAgent(node)) return;
  const sinceLast = age(machine, node.last);
  const isQuiet =
    node.status === "working" && sinceLast > QUIET_AFTER_SECONDS && !childrenOf(node).some(isLive);
  time.classList.toggle("quiet", isQuiet);
  if (isQuiet) setText(time, `quiet ${duration(sinceLast)}`);
  else if (isActive(node)) setText(time, duration(age(machine, node.doing.t)));
  else setText(time, `${duration(sinceLast)} ago`);
}

function renderSummary() {
  const counts = { working: 0, needs_you: 0, idle: 0 };
  walk((machine, node) => {
    if (isAgent(node) && node.status in counts) counts[node.status] += 1;
  });

  const summary = byId("summary");
  const signature = JSON.stringify(counts);
  if (summary.dataset.signature === signature) return;
  summary.dataset.signature = signature;

  const count = (number, label) => {
    const span = element("span");
    span.append(element("b", "", number), ` ${label}`);
    return span;
  };
  const hadFocus = summary.contains(document.activeElement);
  const parts = [count(counts.working, "working")];
  if (counts.needs_you) {
    const button = element("button", "button", `${counts.needs_you} ${counts.needs_you === 1 ? "needs" : "need"} you`);
    button.type = "button";
    button.addEventListener("click", goToNextWaiting);
    parts.push(button);
  }
  if (counts.idle) parts.push(count(counts.idle, "idle"));
  summary.replaceChildren(...parts);
  if (hadFocus) summary.querySelector("button")?.focus();

  if (counts.needs_you > waitingCount) {
    setText(byId("announcement"), `${counts.needs_you} waiting for your answer`);
  } else if (!counts.needs_you) {
    setText(byId("announcement"), "");
  }
  waitingCount = counts.needs_you;

  let badge = "";
  if (counts.needs_you) badge = `(${counts.needs_you}!) `;
  else if (counts.working) badge = `(${counts.working}) `;
  document.title = `${badge}Agent Tree`;
}

function render() {
  if (!machines.length) return;
  const seen = new Set();
  const keys = machines.map((machine) => renderNode(machine, machineNode(machine), seen));
  placeRows(byId("tree"), keys);
  for (const key of rows.keys()) {
    if (!seen.has(key)) rows.delete(key);
  }

  if (!rows.has(focusKey)) focusKey = keys[0];
  for (const [key, row] of rows) row.item.tabIndex = key === focusKey ? 0 : -1;

  byId("loading").hidden = true;
  byId("hint").hidden = machines.length > 1;
  renderSummary();
  renderDetail();
}

// Moving around

function focusRow(key) {
  const row = rows.get(key);
  if (!row) return;
  if (rows.has(focusKey)) rows.get(focusKey).item.tabIndex = -1;
  focusKey = key;
  row.item.tabIndex = 0;
  row.item.focus({ preventScroll: true });
  row.item.querySelector(".row").scrollIntoView({ block: "nearest" });
}

function toggleFold(key, open = collapsed.has(key)) {
  if (open) collapsed.delete(key);
  else collapsed.add(key);
  savePreference("collapsed", [...collapsed]);
  render();
}

function activate(key) {
  const { node, item } = rows.get(key);
  if (isAgent(node) || isMachine(node)) select(key === selectedKey ? null : key);
  else if (item.hasAttribute("aria-expanded")) toggleFold(key);
}

function goToNextWaiting() {
  const waiting = [];
  walk((machine, node, parents) => {
    if (node.status === "needs_you") waiting.push({ machine, node, parents });
  });
  if (!waiting.length) return;
  const current = waiting.findIndex(({ machine, node }) => keyOf(machine, node) === selectedKey);
  const { machine, node, parents } = waiting[(current + 1) % waiting.length];
  for (const parent of parents) collapsed.delete(keyOf(machine, parent));
  savePreference("collapsed", [...collapsed]);
  select(keyOf(machine, node));
  if (!narrowScreen.matches) focusRow(selectedKey);
}

function onTreeClick(event) {
  const rowElement = event.target.closest(".row");
  if (!rowElement) return;
  const { key } = rowElement.parentElement.dataset;
  focusRow(key);
  if (event.target.closest(".fold")) toggleFold(key);
  else activate(key);
}

function onTreeKey(event) {
  if (event.ctrlKey || event.metaKey || event.altKey) return;
  const item = event.target.closest('[role="treeitem"]');
  if (!item) return;
  const { key } = item.dataset;
  const items = [...byId("tree").querySelectorAll('[role="treeitem"]')];
  const index = items.indexOf(item);
  const expanded = item.getAttribute("aria-expanded");
  const goTo = (target) => target && focusRow(target.dataset.key);

  const actions = {
    ArrowDown: () => goTo(items[index + 1]),
    ArrowUp: () => goTo(items[index - 1]),
    Home: () => goTo(items[0]),
    End: () => goTo(items[items.length - 1]),
    ArrowRight: () => {
      if (expanded === "false") toggleFold(key, true);
      else if (expanded === "true") goTo(items[index + 1]);
    },
    ArrowLeft: () => {
      if (expanded === "true") toggleFold(key, false);
      else goTo(item.parentElement.closest('[role="treeitem"]'));
    },
    Enter: () => activate(key),
    " ": () => activate(key),
  };
  if (!actions[event.key]) return;
  event.preventDefault();
  actions[event.key]();
}

// Detail panel

function select(key) {
  const previous = selectedKey;
  selectedKey = key;
  logSignature = "";
  byId("log").replaceChildren();
  byId("charts").replaceChildren();
  byId("detail-message").hidden = true;
  byId("task-text").textContent = "";
  byId("detail").scrollTop = 0;
  render();
  if (key) {
    loadDetail();
    if (narrowScreen.matches) byId("close").focus();
  } else {
    focusRow(previous);
  }
}

function placeDetail() {
  const isOpen = Boolean(selectedKey);
  const coversPage = isOpen && narrowScreen.matches;
  byId("detail").hidden = !isOpen;
  byId("layout").classList.toggle("with-detail", isOpen);
  document.body.classList.toggle("detail-covers-page", coversPage);
  document.querySelector("main").inert = coversPage;
  byId("bar").inert = coversPage;
}

function renderDetail() {
  placeDetail();
  const found = selectedKey && findNode(selectedKey);
  if (!found) return;
  const { node, machine } = found;
  setText(byId("detail-name"), node.name);
  byId("usage").hidden = !isMachine(node) || !machine.resources;
  byId("activity").hidden = isMachine(node);
  renderFacts(isMachine(node) ? machineFacts(machine) : agentFacts(node, machine));
  renderTask(node.prompt || "");
}

function machineFacts(machine) {
  const agents = { sessions: machine.claude.length, working: 0 };
  walk((owner, node) => {
    if (owner === machine && isAgent(node) && node.status === "working") agents.working += 1;
  });
  return [
    ["Status", machine.online ? "Reporting" : "Not reporting"],
    ["Last heard", !machine.online && `${duration(machine.silent)} ago`],
    ["System", SYSTEMS[machine.os] || machine.os],
    ["Sessions", machine.online && String(agents.sessions)],
    ["Working", machine.online && (agents.working === 1 ? "1 agent" : `${agents.working} agents`)],
  ];
}

function agentFacts(node, machine) {
  return [
    ["Status", STATUS_LABELS[node.status]],
    ["Machine", machine.name],
    ["Folder", shortPath(node.cwd), node.cwd],
    ["Model", modelName(node.model)],
    [node.kind === "subagent" ? "Agent type" : "Opened in", ENTRY_POINTS[node.via] || node.via],
    ["Started", node.started && `${duration(age(machine, node.started))} ago`],
    ["Requests", node.requests],
    ["Written", node.out && `${compactNumber(node.out)} tokens`],
    ["Context", node.context && `${compactNumber(node.context)} tokens`],
  ];
}

function renderFacts(allFacts) {
  const facts = allFacts.filter(([, value]) => value);
  const list = byId("facts");
  const signature = JSON.stringify(facts);
  if (list.dataset.signature !== signature) {
    list.dataset.signature = signature;
    list.replaceChildren(
      ...facts.flatMap(([label, value, title]) => {
        const definition = element("dd", "", value);
        if (title) definition.title = title;
        return [element("dt", "", label), definition];
      }),
    );
  }
}

function renderTask(text) {
  const paragraph = byId("task-text");
  byId("task").hidden = !text;
  if (paragraph.textContent === text) return;
  paragraph.textContent = text;
  paragraph.classList.add("clamped");
  const toggle = byId("task-toggle");
  toggle.hidden = paragraph.scrollHeight <= paragraph.clientHeight;
  toggle.setAttribute("aria-expanded", "false");
  toggle.textContent = "Show all";
}

function toggleTask() {
  const isClamped = byId("task-text").classList.toggle("clamped");
  byId("task-toggle").setAttribute("aria-expanded", !isClamped);
  byId("task-toggle").textContent = isClamped ? "Show all" : "Show less";
}

function eventLine(event, status) {
  const line = element("div", "text");
  if (event.kind === "tool") {
    line.append(element("code", "", event.tool), ` ${event.text}`);
    if (event.failed) line.append(" ", element("span", "failed", "Failed"));
    if (event.ms != null) {
      const took = event.ms < 1000 ? `${event.ms}ms` : duration(event.ms / 1000);
      line.append(" ", element("span", "took", took));
    } else if (event.running && status === "needs_you") {
      line.append(" ", element("span", "waiting", "waiting"));
    } else if (event.running && status === "working") {
      line.append(" ", element("span", "running", "running"));
    }
  } else if (event.kind === "prompt") {
    line.append(element("strong", "", "You: "), event.text);
  } else if (event.kind === "error") {
    line.append(element("span", "failed", `Error: ${event.text}`));
  } else if (event.kind === "note") {
    line.append(element("span", "note", event.text));
  } else {
    line.append(event.text);
  }
  return line;
}

function renderLog(events) {
  const status = findNode(selectedKey)?.node.status;
  const signature = JSON.stringify([selectedKey, status, events]);
  if (signature === logSignature) return;
  logSignature = signature;

  const log = byId("log");
  const open = new Set([...log.querySelectorAll("details[open]")].map((details) => details.dataset.key));
  const focused = log.contains(document.activeElement) && document.activeElement.parentElement.dataset.key;

  const items = events.map((event) => {
    const item = element("li");
    const line = eventLine(event, status);
    item.append(element("time", "", clockTime(event.t)));
    if (event.more && event.more !== event.text) {
      const details = element("details");
      details.dataset.key = `${event.t} ${event.tool} ${event.text}`;
      details.open = open.has(details.dataset.key);
      const summary = element("summary");
      summary.append(line);
      details.append(summary, element("pre", "", event.more));
      item.append(details);
    } else {
      item.append(line);
    }
    return item;
  });
  log.replaceChildren(...(items.length ? items : [element("li", "message", "Nothing recorded yet.")]));
  if (focused) {
    const details = [...log.querySelectorAll("details")].find((entry) => entry.dataset.key === focused);
    details?.querySelector("summary").focus({ preventScroll: true });
  }
}

function renderDetailData(events) {
  byId("detail-message").hidden = true;
  if (isMachine(findNode(selectedKey).node)) {
    logSignature = selectedKey;
    renderCharts(byId("charts"), byId("usage-time"), events);
  } else {
    renderLog(events);
  }
}

async function loadDetail() {
  const key = selectedKey;
  const selected = findNode(key);
  // Offline machines, and those running an older version, have no resources to show.
  if (!selected || (isMachine(selected.node) && !selected.machine.resources)) return;
  const separator = key.indexOf("|");
  const query = new URLSearchParams({ machine: key.slice(0, separator), id: key.slice(separator + 1) });
  try {
    const response = await fetch(`api/events?${query}`);
    if (key !== selectedKey || !response.ok) return;
    const { events } = await response.json();
    if (key !== selectedKey || !findNode(key)) return;
    if (events) {
      renderDetailData(events);
    } else if (!logSignature) {
      // The host has to request this from the other machine first.
      setText(byId("detail-message"), `Asking ${findNode(key).machine.name}…`);
      byId("detail-message").hidden = false;
      setTimeout(() => {
        if (key === selectedKey && !logSignature) loadDetail();
      }, 700);
    }
  } catch {
    // The next poll reports connection problems.
  }
}

// Signing in and polling

async function signIn(key) {
  const response = await fetch("api/login", { method: "POST", body: JSON.stringify({ key }) });
  return response.ok;
}

function showSignIn(show) {
  const form = byId("sign-in");
  if (form.hidden === !show) return;
  form.hidden = !show;
  byId("layout").hidden = show;
  byId("filter").hidden = show;
  byId("summary").hidden = show;
  if (show) byId("key").focus();
}

async function onSignIn(event) {
  event.preventDefault();
  const input = byId("key");
  const button = event.target.querySelector("button");
  let problem = "";
  button.disabled = true;
  try {
    if (!(await signIn(input.value.trim()))) problem = "That key is not right. Copy it again from the host.";
  } catch {
    problem = "The host did not answer. Try again.";
  }
  button.disabled = false;
  setText(byId("sign-in-error"), problem);
  input.setAttribute("aria-invalid", Boolean(problem));
  if (problem) {
    input.focus();
  } else {
    input.value = "";
    poll();
  }
}

async function fetchMachines() {
  const response = await fetch("api/tree");
  if (response.status === 401) return null;
  if (!response.ok) throw new Error(`The host answered with status ${response.status}`);
  return (await response.json()).machines;
}

function schedulePoll() {
  clearTimeout(pollTimer);
  pollTimer = setTimeout(poll, document.hidden ? POLL_HIDDEN_MS : POLL_MS);
}

async function poll() {
  clearTimeout(pollTimer);
  const banner = byId("banner");
  let latest;
  try {
    latest = await fetchMachines();
  } catch {
    setText(banner, "Lost contact with the host. This may be out of date. Trying again…");
    banner.hidden = false;
    schedulePoll();
    return;
  }
  banner.hidden = true;
  showSignIn(!latest);
  if (!latest) return;

  schedulePoll();
  machines = latest;
  receivedAt = Date.now();
  render();
  loadDetail();
}

async function start() {
  const key = decodeURIComponent(location.hash.slice(1));
  if (key) {
    history.replaceState(null, "", location.pathname); // keeps the key out of the history
    try {
      await signIn(key);
    } catch {
      // poll() shows the connection problem.
    }
  }
  poll();
}

byId("show-finished").checked = Boolean(readPreference("showFinished"));
byId("show-finished").addEventListener("change", (event) => {
  savePreference("showFinished", event.target.checked);
  render();
});
byId("tree").addEventListener("click", onTreeClick);
byId("tree").addEventListener("keydown", onTreeKey);
byId("close").addEventListener("click", () => select(null));
byId("task-toggle").addEventListener("click", toggleTask);
byId("sign-in").addEventListener("submit", onSignIn);
narrowScreen.addEventListener("change", placeDetail);
document.addEventListener("keydown", (event) => {
  if (event.key === "Escape" && selectedKey) select(null);
});
document.addEventListener("visibilitychange", () => {
  if (!document.hidden && byId("sign-in").hidden) poll();
});
addEventListener("hashchange", () => {
  if (location.hash.length > 1) start();
});
setInterval(() => rows.forEach(renderTime), 1000);
new ResizeObserver(([entry]) => {
  const height = entry.target.offsetHeight;
  document.documentElement.style.setProperty("--bar-height", `${height}px`);
}).observe(byId("bar"));
start();
