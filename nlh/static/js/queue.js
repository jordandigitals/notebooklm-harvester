// Job panel, one line per account at work (D-049), each with its own Stop and Details.
// Harvest queue: each item's status (waiting, downloading with MB, converting with
// percent, saving, saved, failed with reason), elapsed time and a plain estimate of time
// left, Stop (finishes the current safe step), Retry failed and Clear finished.
import { api } from "./api.js";
import { $, el, icon, button, plural } from "./dom.js";

const ITEM_ICON = { saved: "check", failed: "alert", cancelled: "x", skipped: "info" };
const isActive = (j) => j.state === "queued" || j.state === "running";
const finished = new Map(); // account -> its last finished harvest, shown until cleared
const order = []; // accounts in the order they first got a line, so lines never swap places
let last = { jobs: [], handlers: {} }; // what was drawn last, to redraw when a line is cleared

function mmss(s) {
  const t = Math.max(0, Math.round(s));
  const m = Math.floor(t / 60), sec = t % 60;
  return m >= 60 ? `${Math.floor(m / 60)} h ${m % 60} min` : m ? `${m} min ${String(sec).padStart(2, "0")} s` : `${sec} s`;
}

/** Plain estimate of time left, from the items finished so far. */
export function estimate(job) {
  const items = Object.values(job.items);
  const done = items.filter((i) => i.outcome).length;
  if (!done || done >= items.length) return null;
  return (job.elapsed_s / done) * (items.length - done);
}

// A Details list scrolls on its own, and the panel is redrawn every poll. Until the user scrolls a
// list, it follows the item being worked on; once they scroll it, their place is kept for that job.
const userScrolled = new Set(); // job ids

// Details open or closed is remembered in the app's settings (D-032); main.js passes it in. A line
// starts as remembered, and opens or closes on its own after that.
let detailsOpen = false;
const openLines = new Map(); // account -> open or closed, while it has a line
let saveDetails = () => {};

/** Set whether Details starts open, and how to remember a change (called once by main.js). */
export function setQueuePrefs(open, save) {
  detailsOpen = Boolean(open);
  if (save) saveDetails = save;
}

/** Counts for the one-line summary: "3 of 5 done · saved 2 · failed 1". */
function summary(show, items, running) {
  // A job held back by the same-account guard says what it waits for (D-042).
  if (show.state === "queued") return show.message || "Waiting for the job before it to finish.";
  if (show.waiting) return `${show.waiting} · ${harvestCounts(show, items, running)}`; // no download place yet
  return harvestCounts(show, items, running);
}

function harvestCounts(show, items, running) {
  if (show.kind !== "harvest") return show.message || (show.lines.length ? show.lines[show.lines.length - 1] : "");
  const count = (o) => items.filter(([, i]) => i.outcome === o).length;
  // Items left out by Stop are not "done": they are counted on their own.
  const stopped = count("cancelled");
  const done = items.filter(([, i]) => i.outcome && i.outcome !== "cancelled").length;
  const parts = [`${done} of ${items.length} done`, `saved ${count("saved")}`];
  if (count("skipped")) parts.push(`skipped ${count("skipped")}`);
  parts.push(`failed ${count("failed")}`);
  if (stopped) parts.push(`${stopped} not started (stopped)`);
  if (running && done) {
    const left = estimate(show);
    if (left !== null) parts.push(`about ${mmss(left)} left`);
  }
  return parts.join(" · ");
}

/** Draw the panel: one line per account with work going on or a harvest just finished.
 *
 * Each line is compact (D-032): what runs, its state, the counts, Stop or Retry and Clear finished,
 * and Details, which opens the per-item list and the jobs of that account still waiting. While
 * anything runs, #job-box is pinned under the toolbar (class is-pinned); finished lines alone
 * scroll with the page.
 */
export function renderQueue(jobs, handlers = {}) {
  last = { jobs, handlers };
  const box = $("job-box");
  const lines = new Map(); // account -> { show, waiting }
  for (const job of jobs) {
    const key = job.account_id ?? 0;
    if (!isActive(job)) {
      if (job.kind === "harvest") finished.set(key, job);
      continue;
    }
    const line = lines.get(key);
    if (!line) lines.set(key, { show: job, waiting: [] });
    else if (job.state === "running" && line.show.state !== "running") { line.waiting.unshift(line.show); line.show = job; }
    else line.waiting.push(job);
  }
  const anyRunning = lines.size > 0;
  for (const [key, job] of finished) if (!lines.has(key)) lines.set(key, { show: job, waiting: [] });
  for (const key of lines.keys()) if (!order.includes(key)) order.push(key);
  for (let i = order.length - 1; i >= 0; i--) if (!lines.has(order[i])) openLines.delete(order.splice(i, 1)[0]);

  const tops = new Map([...box.querySelectorAll(".job-items")].map((l) => [l.dataset.job, l.scrollTop]));
  const boxTop = box.scrollTop;
  box.classList.toggle("is-pinned", anyRunning);
  const parts = [];
  const note = jobs.find((j) => j.note)?.note;
  if (note) {
    const p = el("p", "job-note");
    p.setAttribute("role", "status");
    p.append(icon("info", "icon icon-sm"), document.createTextNode(note));
    parts.push(p);
  }
  const cards = order.map((key) => [lines.get(key).show, jobLine(key, lines.get(key), handlers)]);
  parts.push(...cards.map(([, card]) => card));
  box.replaceChildren(...parts);
  for (const [show, card] of cards) keepListPlace(card, show, tops.get(show.id) || 0);
  box.scrollTop = boxTop;
}

/** One account's line. */
function jobLine(key, { show, waiting }, { onRetry, onCancel }) {
  const running = isActive(show);
  const card = el("section", "job");
  card.dataset.account = String(key);
  card.setAttribute("aria-label", show.title);
  const items = Object.entries(show.items || {});
  const failed = items.filter(([, i]) => i.outcome === "failed");

  const head = el("div", "job-head");
  const title = el("span", "grow job-title", show.title);
  title.title = show.title;
  head.append(title);
  const JOB_TEXT = { queued: "Waiting", running: "Working", done: "Done", failed: "Finished with problems", cancelled: "Cancelled" };
  const pillText = show.cancelling ? "Stopping after this step" : show.waiting ? "Waiting" : JOB_TEXT[show.state] || show.state;
  head.append(el("span", `pill st-${show.cancelling ? "running" : show.state}`, pillText));
  const sum = el("span", "hint job-sum", summary(show, items, running));
  head.append(sum);
  if (waiting.length) head.append(el("span", "hint job-more", `${waiting.length} more waiting`));
  const actions = el("span", "job-actions");
  const hasDetails = (show.kind === "harvest" && items.length > 0) || waiting.length > 0;
  if (!openLines.has(key)) openLines.set(key, detailsOpen); // from now on only its own button changes it
  const open = openLines.get(key);
  let details = null;
  if (hasDetails) {
    details = el("div", "job-details");
    details.id = `job-details-${show.id}`;
    const toggle = button("Details", { cls: "btn btn-sm btn-ghost job-toggle", iconName: "chevron" });
    toggle.setAttribute("aria-controls", details.id);
    toggle.setAttribute("aria-expanded", String(open));
    toggle.addEventListener("click", () => {
      const now = toggle.getAttribute("aria-expanded") !== "true";
      openLines.set(key, now);
      toggle.setAttribute("aria-expanded", String(now));
      details.hidden = !now;
      detailsOpen = now;
      saveDetails(now);
    });
    actions.append(toggle);
  }
  if (running && show.kind === "harvest" && !show.cancelling) {
    const stop = button("Stop", { cls: "btn btn-sm", iconName: "x", onClick: () => onCancel && onCancel(show) });
    stop.title = "Stop after the current step (nothing is left half-saved)";
    actions.append(stop);
  }
  if (!running && failed.length && onRetry) {
    actions.append(button(`Retry ${plural(failed.length, "failed item")}`, { cls: "btn btn-sm btn-primary", iconName: "refresh", onClick: () => onRetry(show, failed) }));
  }
  if (!running) actions.append(button("Clear finished", { cls: "btn btn-sm btn-ghost", onClick: () => { finished.delete(key); renderQueue(last.jobs.filter(isActive), last.handlers); } }));
  head.append(actions);
  card.append(head);

  const bar = el("div", "bar bar-thin");
  bar.setAttribute("role", "progressbar");
  bar.setAttribute("aria-label", show.title);
  const fill = el("span", "bar-fill");
  if (show.kind === "harvest") {
    const pct = Math.round((show.pct || 0) * 100);
    fill.style.setProperty("--pct", `${pct}%`);
    bar.setAttribute("aria-valuenow", String(pct));
    bar.setAttribute("aria-valuemin", "0");
    bar.setAttribute("aria-valuemax", "100");
  } else if (running) bar.classList.add("indeterminate");
  bar.append(fill);
  card.append(bar);

  if (details) {
    details.hidden = !open;
    const done = items.filter(([, i]) => i.outcome && i.outcome !== "cancelled").length; // as in summary()
    const left = running ? estimate(show) : null;
    if (items.length) details.append(el("p", "hint", `${done} of ${items.length} done · ${mmss(show.elapsed_s || 0)} elapsed`
      + (left !== null ? ` · about ${mmss(left)} left` : running && !done ? " · estimating time left" : "")
      + (show.message ? ` · ${show.message}` : "")));
    const list = el("ol", "job-items");
    list.dataset.job = show.id;
    for (const [id, it] of items.slice(0, 200)) {
      const li = el("li");
      li.dataset.id = id;
      const jh = el("div", "jh");
      const name = el("span", "jt");
      if (ITEM_ICON[it.outcome]) name.append(icon(ITEM_ICON[it.outcome], "icon icon-sm"));
      name.append(document.createTextNode(it.title));
      jh.append(name, el("span", it.outcome === "failed" ? "jerr" : "", it.step));
      const b = el("div", "bar bar-thin");
      const f = el("span", "bar-fill");
      const working = show.current === id && !it.outcome;
      if (working && (it.pct === null || it.pct === undefined)) b.classList.add("indeterminate");
      else f.style.setProperty("--pct", `${Math.round((it.outcome ? 1 : it.pct || 0) * 100)}%`);
      if (it.outcome === "failed") b.classList.add("failed");
      b.append(f);
      li.append(jh, b);
      list.append(li);
    }
    if (items.length > 200) list.append(el("li", "hint", `${items.length - 200} more in this job.`));
    // Any scroll the user starts on the list (wheel, touch, scrollbar, keys) stops the follow.
    for (const ev of ["wheel", "touchstart", "pointerdown", "keydown"]) {
      list.addEventListener(ev, () => { userScrolled.add(show.id); }, { passive: true });
    }
    if (items.length) details.append(list);
    if (waiting.length) details.append(waitingList(waiting, onCancel));
    card.append(details);
  }
  return card;
}

/** The jobs of this account that wait for the one above, each harvest with its own Stop. */
function waitingList(waiting, onCancel) {
  const list = el("ul", "job-waiting");
  list.setAttribute("aria-label", "Waiting for this account");
  for (const j of waiting) {
    const li = el("li");
    li.append(el("span", "jt", j.title), el("span", "hint", j.cancelling ? "Stopping" : "Waiting its turn"));
    if (j.kind === "harvest" && !j.cancelling) li.append(button("Stop", { cls: "btn btn-sm btn-ghost", iconName: "x", onClick: () => onCancel && onCancel(j) }));
    list.append(li);
  }
  return list;
}

/** After a redraw: put a Details list back where it was; until the user scrolls it, keep the
 * item being worked on in view. */
function keepListPlace(card, show, oldTop) {
  const list = card.querySelector(".job-items");
  if (!list || list.closest("[hidden]")) return;
  list.scrollTop = oldTop;
  if (userScrolled.has(show.id) || !show.current) return;
  const cur = list.querySelector(`li[data-id="${CSS.escape(String(show.current))}"]`);
  if (!cur) return;
  const rel = cur.getBoundingClientRect().top - list.getBoundingClientRect().top;
  if (rel < 0 || rel + cur.offsetHeight > list.clientHeight) {
    list.scrollTop = Math.max(0, list.scrollTop + rel - (list.clientHeight - cur.offsetHeight) / 2);
  }
}

/** Start a retry job for the failed items of a finished job. */
export function retryItems(failed) {
  const items = failed.map(([id, it]) => ({ account_id: it.account_id, artifact_id: id }));
  const redownload = failed.filter(([, it]) => it.redo).map(([id]) => id);
  return api("/api/harvest", { method: "POST", body: { items, redownload } });
}
