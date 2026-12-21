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

const TIER_ORDER = ["standard", "batch", "flex", "priority", "fast", "ultrafast", "contributor"];
const cap = (s) => s ? s.charAt(0).toUpperCase() + s.slice(1) : s;
const tierRank = (t) => { const i = TIER_ORDER.indexOf(t); return i < 0 ? TIER_ORDER.length : i; };

function tiersOf(item) { return item.tiers || {}; }

// The value's name without its tiers: "Gemini 3.6 Flash, batch, Input price, paid tier" ->
// "Gemini 3.6 Flash, Input price". Rows that differ only in tier share it.
function subject(item) {
  const { service, plan } = tiersOf(item);
  let label = item.label || item.key;
  if (service) label = label.replace(", " + service + ",", ",");
  if (plan) label = label.replace(", " + plan + " tier", "");
  return label;
}

function subjectKey(item) {
  const { service, plan } = tiersOf(item);
  const parts = item.key.split("/");
  for (const t of [service, plan]) {
    const i = t ? parts.indexOf(t) : -1;
    if (i >= 0) parts.splice(i, 1);
  }
  return parts.join("/");
}

// Where on the vendor page the value is, step by step, for someone checking it there.
function locator(item) {
  const src = item.source || {};
  const { service, plan } = tiersOf(item);
  const steps = [];
  if (src.heading) {
    const section = service && src.heading.endsWith(", " + service)
      ? src.heading.slice(0, -(service.length + 2)) : src.heading;
    steps.push(section + " section");
  }
  if (service) steps.push(cap(service) + " tab");
  const row = src.cells && src.cells[0] && src.cells[0][1] && src.cells[0][1][0];
  if (row) steps.push("“" + row + "” row");
  if (plan) steps.push(cap(plan) + " Tier column");
  return steps.join(" → ");
}

function sourceLink(item, text) {
  const src = item.source || { url: item.source_url };
  return el("a", { class: "src", href: src.url, rel: "noopener noreferrer", target: "_blank",
    title: "Open this section on the vendor page", text: text || "source ↗" });
}

function previewBox(members) {
  const box = el("div", { class: "preview-box" });
  for (const item of members) {
    const src = item.source || { url: item.source_url };
    const part = el("div", { class: "preview-part" });
    part.append(el("div", { class: "preview-head" },
      el("span", { text: locator(item) || src.heading || vendorName(item.vendor) + " pricing page" }),
      sourceLink(item, "open on the vendor page ↗")));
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
      part.append(el("div", { class: "table-wrap" },
        el("table", { class: "cells" }, el("thead", {}, head), el("tbody", {}, row))));
    } else if (item.kind === "text" && (item.after || item.before)) {
      part.append(el("blockquote", { text: item.after || item.before }));
    } else {
      part.append(el("p", { class: "empty", text: "No preview for this value. Open the page to see it in context." }));
    }
    box.append(part);
  }
  const fetched = members[0].evidence && members[0].evidence.fetched_at;
  if (fetched) box.append(el("p", { class: "fineprint", text: "As stated on the page when it was fetched, " + moment(fetched) + "." }));
  return box;
}

function tierChips(members) {
  const services = [...new Set(members.map((m) => tiersOf(m).service).filter(Boolean))].sort((a, b) => tierRank(a) - tierRank(b));
  const plans = [...new Set(members.map((m) => tiersOf(m).plan).filter(Boolean))];
  const box = el("div", { class: "tiers" });
  for (const s of services) box.append(el("span", { class: "chip tier", text: s }));
  for (const p of plans) box.append(el("span", { class: "chip plan", text: p + " tier" }));
  return services.length || plans.length ? box : null;
}

function matches(item, text) {
  if (!text) return true;
  const { service, plan } = tiersOf(item);
  const hay = [item.vendor, item.key, item.label, item.before, item.after, service, plan].join(" ").toLowerCase();
  return text.split(/\s+/).every((word) => hay.includes(word));
}

function groupRows(rows) {
  const groups = new Map();
  for (const item of rows) {
    const id = [item.vendor, subjectKey(item), item.kind, item.unit, item.currency, item.before, item.after].join("\u0000");
    if (!groups.has(id)) groups.set(id, []);
    groups.get(id).push(item);
  }
  return [...groups.values()].map((members) =>
    members.sort((a, b) => tierRank(tiersOf(a).service) - tierRank(tiersOf(b).service)));
}

function renderDeadlines() {
  const vendor = $("vendor").value, status = $("status").value;
  const tier = $("tier").value, plan = $("plan").value;
  const text = $("search").value.trim().toLowerCase();
  const items = state.deadlines.filter((i) =>
    (!vendor || i.vendor === vendor) && (!status || i.status === status) &&
    (!tier || tiersOf(i).service === tier) && (!plan || tiersOf(i).plan === plan) && matches(i, text));
  const root = $("deadlines");
  root.replaceChildren();
  if (!items.length) {
    root.append(el("p", { class: "empty", text: state.deadlines.length ? "Nothing matches." : "No deadlines yet." }));
    return;
  }
  // By date and status: on one date, a UTC value can be in effect hours before a Pacific one.
  const byDay = { upcoming: new Map(), in_effect: new Map() };
  for (const item of items) {
    const days = item.status === "upcoming" ? byDay.upcoming : byDay.in_effect;
    if (!days.has(item.effective_date)) days.set(item.effective_date, []);
    days.get(item.effective_date).push(item);
  }
  // Upcoming first (soonest at the top), then what is already in effect (most recent first).
  const upcoming = [...byDay.upcoming].sort(([a], [b]) => a.localeCompare(b));
  const past = [...byDay.in_effect].sort(([a], [b]) => b.localeCompare(a));
  for (const [day, rows] of [...upcoming, ...past]) {
    const groups = groupRows(rows);
    const isUpcoming = rows[0].status === "upcoming";
    const body = el("tbody");
    for (const members of groups) {
      const first = members[0];
      const preview = el("tr", { class: "preview", hidden: "" },
        el("td", { colspan: "4" }, previewBox(members)));
      const toggle = el("button", { type: "button", class: "toggle", "aria-expanded": "false",
        title: "Show this value as the page states it" },
        members.length > 1 || tiersOf(first).service ? subject(first) : (first.label || first.key));
      toggle.addEventListener("click", () => {
        const open = preview.hidden;
        preview.hidden = !open;
        toggle.setAttribute("aria-expanded", String(open));
      });
      const what = el("td", { class: "what" }, toggle, " ", sourceLink(first));
      const chips = tierChips(members);
      if (chips) what.append(chips);
      body.append(el("tr", {},
        el("td", {}, vendorName(first.vendor)), what, valueCell(first), directionCell(first)), preview);
    }
    const summary = groups.length === rows.length
      ? rows.length + (rows.length === 1 ? " item" : " items")
      : rows.length + " values in " + groups.length + " groups";
    root.append(el("div", { class: "group" },
      el("h3", {}, longDate(day),
        el("span", { class: "chip " + (isUpcoming ? "upcoming" : ""), text: isUpcoming ? "upcoming" : "in effect" }),
        el("span", { class: "count", text: summary })),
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
      el("td", { class: "what" }, c.value_label || c.key, tierChips([c])),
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
    const services = [...new Set(state.deadlines.map((i) => tiersOf(i).service).filter(Boolean))]
      .sort((a, b) => tierRank(a) - tierRank(b));
    for (const s of services) $("tier").append(el("option", { value: s, text: cap(s) }));
    const plans = [...new Set(state.deadlines.map((i) => tiersOf(i).plan).filter(Boolean))].sort();
    for (const p of plans) $("plan").append(el("option", { value: p, text: cap(p) }));
    $("tier-label").hidden = !services.length;
    $("plan-label").hidden = !plans.length;
    const asOf = deadlines.as_of || changes.as_of;
    $("meta").textContent = (asOf ? "Data as of " + moment(asOf) + ". " : "") +
      state.deadlines.length + " deadlines, " + state.changes.length + " recorded changes.";
  } catch (err) {
    $("meta").textContent = "The data is not published yet (" + err.message + ").";
  }
  for (const id of ["vendor", "status", "tier", "plan", "search"]) $(id).addEventListener("input", render);
  render();
}

main();
