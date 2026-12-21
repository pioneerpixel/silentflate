"use strict";

// Renders the two files silentflate exports. All page text is set with textContent:
// the values come from vendor pages and are never treated as markup.

const DATA = "data/silentflate/";
const VENDORS = { openai: "OpenAI", google: "Google" };
const LABELS = {
  PRICE_INCREASE: "Price increase", PRICE_DECREASE: "Price decrease", LIMIT_CHANGE: "Limit change",
  VALUE_CHANGED: "Changed", VALUE_ADDED: "Added", VALUE_REMOVED: "Removed",
  SCHEDULE_ANNOUNCED: "Schedule announced", SCHEDULE_CHANGED: "Schedule changed",
  SCHEDULE_WITHDRAWN: "Schedule withdrawn", SCHEDULE_TIDIED: "Schedule tidied",
};

const $ = (id) => document.getElementById(id);
const state = { deadlines: [], changes: [] };

function el(tag, props = {}, ...children) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(props)) {
    if (k === "class") node.className = v;
    else if (k === "text") node.textContent = v;
    else node.setAttribute(k, v);
  }
  for (const child of children) {
    if (child == null) continue;
    node.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return node;
}

function vendorName(v) { return VENDORS[v] || v; }

function unitText(unit) {
  if (!unit) return "";
  return unit.replace(/_/g, " ").replace(/\b1m\b/g, "1M").replace(/^per /, "per ");
}

function money(value, currency) {
  if (value == null) return "none";
  return currency === "USD" ? "$" + value : value + (currency ? " " + currency : "");
}

function percent(before, after) {
  const a = Number(before), b = Number(after);
  if (!isFinite(a) || !isFinite(b) || a === 0) return "";
  const p = Math.round(((b - a) / a) * 100);
  return (p > 0 ? "+" : "") + p + "%";
}

function longDate(day) {
  const d = new Date(day + "T00:00:00Z");
  return d.toLocaleDateString(undefined, { year: "numeric", month: "long", day: "numeric", timeZone: "UTC" });
}

function moment(iso) {
  return iso ? new Date(iso).toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" }) : "";
}

function valueCell(item) {
  if (item.kind === "price" || item.kind === "limit") {
    const show = (v) => item.kind === "price" ? money(v, item.currency) : (v == null ? "none" : v);
    const cell = el("td", { class: "num" }, show(item.before), " → ", show(item.after));
    const unit = unitText(item.unit);
    if (unit) cell.append(el("div", { class: "unit", text: unit }));
    return cell;
  }
  const box = el("td", { class: "text-change" });
  if (item.before) box.append(el("div", { class: "was", text: item.before }));
  if (item.after) box.append(el("div", { text: item.after }));
  if (!item.before && !item.after) box.textContent = "none";
  return box;
}

function directionCell(item) {
  if (item.direction === "increase") return el("td", { class: "num up" }, "▲ ", percent(item.before, item.after));
  if (item.direction === "decrease") return el("td", { class: "num down" }, "▼ ", percent(item.before, item.after));
  return el("td", { class: "num", text: item.kind === "text" ? "notice" : "" });
}

function previewBox(item) {
  const src = item.source || { url: item.source_url };
  const box = el("div", { class: "preview-box" });
  box.append(el("div", { class: "preview-head" },
    el("span", { text: src.heading || vendorName(item.vendor) + " pricing page" }),
    el("a", { href: src.url, rel: "noopener noreferrer", target: "_blank", text: "open on the vendor page ↗" })));
  if (src.cells && src.cells.length) {
    const head = el("tr"), row = el("tr");
    for (const [header, lines] of src.cells) {
      head.append(el("th", { text: header }));
      const cell = el("td");
      (Array.isArray(lines) ? lines : [lines]).forEach((line, i) => {
        if (i) cell.append(el("br"));
        cell.append(String(line));
      });
      row.append(cell);
    }
    box.append(el("div", { class: "table-wrap" },
      el("table", { class: "cells" }, el("thead", {}, head), el("tbody", {}, row))));
  } else if (item.kind === "text" && (item.after || item.before)) {
    box.append(el("blockquote", { text: item.after || item.before }));
  } else {
    box.append(el("p", { class: "empty", text: "No preview for this value. Open the page to see it in context." }));
  }
  const fetched = item.evidence && item.evidence.fetched_at;
  if (fetched) box.append(el("p", { class: "fineprint", text: "As stated on the page when it was fetched, " + moment(fetched) + "." }));
  return box;
}

function matches(item, text) {
  if (!text) return true;
  const hay = [item.vendor, item.key, item.label, item.before, item.after].join(" ").toLowerCase();
  return text.split(/\s+/).every((word) => hay.includes(word));
}

function renderDeadlines() {
  const vendor = $("vendor").value, status = $("status").value;
  const text = $("search").value.trim().toLowerCase();
  const items = state.deadlines.filter((i) =>
    (!vendor || i.vendor === vendor) && (!status || i.status === status) && matches(i, text));
  const root = $("deadlines");
  root.replaceChildren();
  if (!items.length) {
    root.append(el("p", { class: "empty", text: state.deadlines.length ? "Nothing matches." : "No deadlines yet." }));
    return;
  }
  const byDay = new Map();
  for (const item of items) {
    if (!byDay.has(item.effective_date)) byDay.set(item.effective_date, []);
    byDay.get(item.effective_date).push(item);
  }
  // Upcoming first (soonest at the top), then what is already in effect (most recent first).
  const days = [...byDay.keys()];
  const upcoming = days.filter((d) => byDay.get(d).some((i) => i.status === "upcoming")).sort();
  const past = days.filter((d) => !upcoming.includes(d)).sort().reverse();
  for (const day of [...upcoming, ...past]) {
    const rows = byDay.get(day);
    const isUpcoming = rows.some((i) => i.status === "upcoming");
    const body = el("tbody");
    for (const item of rows) {
      const src = item.source || { url: item.source_url };
      const preview = el("tr", { class: "preview", hidden: "" },
        el("td", { colspan: "4" }, previewBox(item)));
      const toggle = el("button", { type: "button", class: "toggle", "aria-expanded": "false",
        title: "Show this value as the page states it" }, item.label || item.key);
      toggle.addEventListener("click", () => {
        const open = preview.hidden;
        preview.hidden = !open;
        toggle.setAttribute("aria-expanded", String(open));
      });
      body.append(el("tr", {},
        el("td", {}, vendorName(item.vendor)),
        el("td", { class: "what" }, toggle, " ",
          el("a", { class: "src", href: src.url, rel: "noopener noreferrer", target: "_blank",
            title: "Open this section on the vendor page", text: "source ↗" })),
        valueCell(item),
        directionCell(item)), preview);
    }
    root.append(el("div", { class: "group" },
      el("h3", {}, longDate(day),
        el("span", { class: "chip " + (isUpcoming ? "upcoming" : ""), text: isUpcoming ? "upcoming" : "in effect" }),
        el("span", { class: "count", text: rows.length + (rows.length === 1 ? " item" : " items") })),
      el("div", { class: "table-wrap" },
        el("table", {},
          el("thead", {}, el("tr", {}, el("th", { text: "Vendor" }), el("th", { text: "What" }),
            el("th", { text: "Before → after" }), el("th", { text: "Change" }))),
          body))));
  }
}

function segmentValue(change, side) {
  const seg = change[side + "_segment"];
  if (seg) return seg.value;
  const value = change[side];
  if (!value) return null;
  return value.timeline.map((s) => s.value).join(" / ");
}

function renderChanges() {
  const root = $("changes");
  root.replaceChildren();
  const vendor = $("vendor").value;
  const rows = state.changes
    .filter((c) => !vendor || c.vendor === vendor)
    .sort((a, b) => (b.detected_at || "").localeCompare(a.detected_at || ""))
    .slice(0, 100);
  if (!rows.length) {
    root.append(el("p", { class: "empty", text: "No changes recorded yet. Each run compares the pages with the last verified snapshot; changes appear here when a value moves." }));
    return;
  }
  const body = el("tbody");
  for (const c of rows) {
    const value = c.after || c.before || {};
    const show = (v) => value.kind === "price" ? money(v, value.currency) : (v == null ? "none" : v);
    body.append(el("tr", {},
      el("td", { class: "num", text: moment(c.effective_at) }),
      el("td", {}, vendorName(c.vendor)),
      el("td", { class: "what", text: c.value_label || c.key }),
      el("td", {}, el("span", { class: "chip", text: LABELS[c.label] || c.label })),
      el("td", { class: "text-change" }, show(segmentValue(c, "before")), " → ", show(segmentValue(c, "after")))));
  }
  root.append(el("div", { class: "table-wrap" },
    el("table", {},
      el("thead", {}, el("tr", {}, el("th", { text: "Effective" }), el("th", { text: "Vendor" }),
        el("th", { text: "What" }), el("th", { text: "Kind" }), el("th", { text: "Before → after" }))),
      body)));
}

function render() { renderDeadlines(); renderChanges(); }

async function load(name) {
  const response = await fetch(DATA + name, { cache: "no-cache" });
  if (!response.ok) throw new Error(name + ": HTTP " + response.status);
  return response.json();
}

async function main() {
  try {
    const [deadlines, changes] = await Promise.all([load("deadlines.json"), load("changes.json")]);
    state.deadlines = deadlines.items || [];
    state.changes = changes.changes || [];
    const vendors = [...new Set(state.deadlines.map((i) => i.vendor))].sort();
    for (const v of vendors) $("vendor").append(el("option", { value: v, text: vendorName(v) }));
    const asOf = deadlines.as_of || changes.as_of;
    $("meta").textContent = (asOf ? "Data as of " + moment(asOf) + ". " : "") +
      state.deadlines.length + " deadlines, " + state.changes.length + " recorded changes.";
  } catch (err) {
    $("meta").textContent = "The data is not published yet (" + err.message + ").";
  }
  for (const id of ["vendor", "status", "search"]) $(id).addEventListener("input", render);
  render();
}

main();
