// CPU, memory and GPU use: the meters in the tree and the charts in the detail panel.

import { duration, element, setText } from "./common.js";

const HIGH_PERCENT = 90;
const WINDOW_SECONDS = 300;
const SVG_NAMESPACE = "http://www.w3.org/2000/svg";

const isNumber = (value) => typeof value === "number";
const percentOf = (memory) => (memory ? (100 * memory.used) / memory.total : null);
const formatPercent = (value) => `${Math.round(value)}%`;

function formatMemory({ used, total }) {
  const gigabytes = (bytes) => (bytes / 1024 ** 3).toFixed(1);
  return `${gigabytes(used)} of ${gigabytes(total)} GB`;
}

// Meters

/** Combine all GPUs of a machine: their average load and total memory. */
function combineGpus(gpus) {
  const loads = gpus.map((gpu) => gpu.load).filter(isNumber);
  const memories = gpus.map((gpu) => gpu.memory).filter(Boolean);
  const sum = (values) => values.reduce((total, value) => total + value, 0);
  return {
    load: loads.length ? sum(loads) / loads.length : null,
    memory: memories.length
      ? { used: sum(memories.map((m) => m.used)), total: sum(memories.map((m) => m.total)) }
      : null,
  };
}

function measure(resources) {
  if (!resources) return [];
  const gpu = combineGpus(resources.gpus);
  return [
    { label: "CPU", percent: resources.cpu },
    { label: "Memory", percent: percentOf(resources.memory) },
    { label: "GPU", percent: gpu.load },
    { label: "GPU memory", percent: percentOf(gpu.memory) },
  ].filter(({ percent }) => isNumber(percent));
}

export function describeUsage(resources) {
  return measure(resources)
    .map(({ label, percent }) => `${label} ${formatPercent(percent)}`)
    .join(", ");
}

function createMeter(label) {
  const meter = element("div", "meter");
  const track = element("div", "track");
  track.append(element("div", "fill"));
  meter.append(element("span", "", label), track, element("span", "value"));
  return meter;
}

export function renderMeters(container, resources) {
  const measures = measure(resources);
  container.hidden = measures.length === 0;
  const labels = measures.map(({ label }) => label).join();
  if (container.dataset.labels !== labels) {
    container.dataset.labels = labels;
    container.replaceChildren(...measures.map(({ label }) => createMeter(label)));
  }
  measures.forEach(({ percent }, index) => {
    const meter = container.children[index];
    meter.classList.toggle("high", percent >= HIGH_PERCENT);
    meter.querySelector(".fill").style.transform = `scaleX(${Math.min(percent, 100) / 100})`;
    setText(meter.querySelector(".value"), formatPercent(percent));
  });
}

// Charts

let charts = [];
let timeLabel = null;
let end = 0;
let inspected = null; // the inspected time, in seconds before the end

function memoryPoint(memory) {
  return memory ? { percent: percentOf(memory), text: formatMemory(memory) } : null;
}

function loadPoint(percent, temperature) {
  if (!isNumber(percent)) return null;
  const suffix = isNumber(temperature) ? `, ${Math.round(temperature)} °C` : "";
  return { percent, text: formatPercent(percent) + suffix };
}

function buildSeries(samples) {
  const series = [
    { label: "CPU", read: (sample) => loadPoint(sample.cpu) },
    { label: "Memory", read: (sample) => memoryPoint(sample.memory) },
  ];
  const { gpus } = samples[samples.length - 1];
  gpus.forEach(({ name }, index) => {
    const label = gpus.length > 1 ? `GPU ${index + 1}` : "GPU";
    series.push({
      label: `${label}: ${name}`,
      read: ({ gpus: all }) => all[index] && loadPoint(all[index].load, all[index].temperature),
    });
    series.push({
      label: `${label} memory`,
      read: ({ gpus: all }) => all[index] && memoryPoint(all[index].memory),
    });
  });
  return series
    .map(({ label, read }) => ({
      label,
      points: samples.map((sample) => ({ t: sample.t, ...read(sample) })),
    }))
    .filter(({ points }) => points.some(({ percent }) => isNumber(percent)));
}

const xOf = (t) => 100 * (1 - (end - t) / WINDOW_SECONDS);
const yOf = (percent) => 100 - Math.min(percent, 100);

function createChart(label) {
  const root = element("div", "chart");
  const head = element("div", "chart-head");
  const name = element("span", "label", label);
  name.title = label;
  const value = element("span", "value");
  head.append(name, value);

  const svg = document.createElementNS(SVG_NAMESPACE, "svg");
  svg.setAttribute("viewBox", "0 0 100 100");
  svg.setAttribute("preserveAspectRatio", "none");
  svg.setAttribute("role", "img");
  const [area, line] = ["area", "line"].map((className) => {
    const path = document.createElementNS(SVG_NAMESPACE, "path");
    path.setAttribute("class", className);
    svg.append(path);
    return path;
  });

  const plot = element("div", "plot");
  const crosshair = element("div", "crosshair");
  const point = element("div", "point");
  plot.append(svg, crosshair, point);
  root.append(head, plot);
  return { label, root, value, svg, area, line, crosshair, point, points: [] };
}

function drawChart(chart) {
  const visible = chart.points.filter(({ t, percent }) => isNumber(percent) && xOf(t) >= 0);
  if (!visible.length) return;
  const line = visible.map(({ t, percent }) => `${xOf(t).toFixed(2)} ${yOf(percent).toFixed(2)}`);
  chart.line.setAttribute("d", `M${line.join("L")}`);
  const [first, last] = [visible[0], visible[visible.length - 1]];
  chart.area.setAttribute("d", `M${xOf(first.t)} 100L${line.join("L")}L${xOf(last.t)} 100Z`);

  const percents = visible.map(({ percent }) => percent);
  const [lowest, highest] = [Math.min(...percents), Math.max(...percents)].map(formatPercent);
  chart.svg.setAttribute(
    "aria-label",
    `${chart.label}: now ${last.text}, between ${lowest} and ${highest} in the last 5 minutes`,
  );
}

/** Show the values at the inspected time, or the latest ones. */
function showValues() {
  const isInspecting = inspected !== null;
  let shownTime = end;
  for (const chart of charts) {
    const known = chart.points.filter(({ percent }) => isNumber(percent));
    const target = end - (inspected || 0);
    const nearest = known.reduce((best, candidate) =>
      Math.abs(candidate.t - target) < Math.abs(best.t - target) ? candidate : best,
    );
    shownTime = nearest.t;
    setText(chart.value, nearest.text);
    chart.crosshair.hidden = !isInspecting;
    chart.point.hidden = !isInspecting;
    const left = `${xOf(nearest.t)}%`;
    chart.crosshair.style.left = left;
    chart.point.style.left = left;
    chart.point.style.top = `${yOf(nearest.percent)}%`;
  }
  setText(timeLabel, isInspecting ? `${duration(end - shownTime)} ago` : "");
}

function inspect(secondsBeforeEnd) {
  inspected = secondsBeforeEnd;
  if (charts.length) showValues();
}

function onPointerMove(event) {
  const plot = event.currentTarget.querySelector(".plot");
  if (!plot) return;
  const { left, width } = plot.getBoundingClientRect();
  const position = Math.min(1, Math.max(0, (event.clientX - left) / width));
  inspect((1 - position) * WINDOW_SECONDS);
}

function onKey(event) {
  const steps = { ArrowLeft: 15, ArrowRight: -15 };
  if (!(event.key in steps)) return;
  event.preventDefault();
  inspect(Math.min(WINDOW_SECONDS, Math.max(0, (inspected || 0) + steps[event.key])));
}

export function renderCharts(container, time, samples) {
  if (!samples.length) return;
  timeLabel = time;
  end = samples[samples.length - 1].t;
  const series = buildSeries(samples);
  const labels = series.map(({ label }) => label).join("\n");
  if (!container.children.length || container.dataset.labels !== labels) {
    container.dataset.labels = labels;
    inspected = null;
    charts = series.map(({ label }) => createChart(label));
    container.replaceChildren(...charts.map(({ root }) => root));
    container.onpointermove = onPointerMove;
    container.onpointerleave = () => inspect(null);
    container.onkeydown = onKey;
    container.onblur = () => inspect(null);
  }
  charts.forEach((chart, index) => {
    chart.points = series[index].points;
    drawChart(chart);
  });
  if (charts.length) showValues();
}
