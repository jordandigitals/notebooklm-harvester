// Harvest queue panel: each item's status (waiting, downloading with MB, converting with
// percent, saving, saved, failed with reason), elapsed time and a plain estimate of time
// left, Stop (finishes the current safe step), Retry failed and Clear finished.
import { api } from "./api.js";
import { $, el, icon, button, plural } from "./dom.js";

const ITEM_ICON = { saved: "check", failed: "alert", cancelled: "x", skipped: "info" };
let finished = null; // the last finished job, shown until cleared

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

// The Details list scrolls on its own, and the queue is redrawn every poll. Until the user scrolls the
// list, it follows the item being worked on; once they scroll it, their place is kept for that job.
const follow = { job: null, user: false };

// Details open or closed is remembered in the app's settings (D-032); main.js passes it in.
let detailsOpen = false;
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

/** Draw the queue for a job (running, or the last finished one until cleared).
 *
 * One compact line (D-032): what runs, its state, the counts, Stop or Retry and Clear finished,
 * and Details, which opens the per-item list. While a job runs, #job-box is pinned under the
 * toolbar (class is-pinned); a finished job scrolls with the page.
 */
export function renderQueue(job, { onRetry, onCancel } = {}) {
  const box = $("job-box");
  if (job && !["queued", "running"].includes(job.state) && job.kind === "harvest") finished = job;
  const show = job && ["queued", "running"].includes(job.state) ? job : finished;
  if (!show) { box.replaceChildren(); box.classList.remove("is-pinned"); return; }
  const running = ["queued", "running"].includes(show.state);
  box.classList.toggle("is-pinned", running);
  const card = el("section", "job");
  card.setAttribute("aria-label", "Harvest queue");
  const items = Object.entries(show.items || {});
  const failed = items.filter(([, i]) => i.outcome === "failed");

  const head = el("div", "job-head");
  const title = el("span", "grow job-title", show.title);
  title.title = show.title;
  head.append(title);
  const JOB_TEXT = { queued: "Waiting", running: "Working", done: "Done", failed: "Finished with problems", cancelled: "Cancelled" };
  const pillText = show.cancelling ? "Stopping after this step" : JOB_TEXT[show.state] || show.state;
  head.append(el("span", `pill st-${show.cancelling ? "running" : show.state}`, pillText));
  const sum = el("span", "hint job-sum", summary(show, items, running));
  head.append(sum);
  const actions = el("span", "job-actions");
  const hasDetails = show.kind === "harvest" && items.length > 0;
  let details = null;
  if (hasDetails) {
    details = el("div", "job-details");
    details.id = "job-details";
    const toggle = button("Details", { cls: "btn btn-sm btn-ghost job-toggle", iconName: "chevron" });
    toggle.setAttribute("aria-controls", "job-details");
    toggle.setAttribute("aria-expanded", String(detailsOpen));
    toggle.addEventListener("click", () => {
      detailsOpen = !detailsOpen;
      toggle.setAttribute("aria-expanded", String(detailsOpen));
      details.hidden = !detailsOpen;
      saveDetails(detailsOpen);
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
  if (!running) actions.append(button("Clear finished", { cls: "btn btn-sm btn-ghost", onClick: () => { finished = null; box.replaceChildren(); box.classList.remove("is-pinned"); } }));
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
    details.hidden = !detailsOpen;
    const done = items.filter(([, i]) => i.outcome && i.outcome !== "cancelled").length; // as in summary()
    const left = running ? estimate(show) : null;
    details.append(el("p", "hint", `${done} of ${items.length} done · ${mmss(show.elapsed_s || 0)} elapsed`
      + (left !== null ? ` · about ${mmss(left)} left` : running && !done ? " · estimating time left" : "")
      + (show.message ? ` · ${show.message}` : "")));
    const list = el("ol", "job-items");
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
      list.addEventListener(ev, () => { follow.user = true; }, { passive: true });
    }
    details.append(list);
    card.append(details);
  }
  const oldList = box.querySelector(".job-items");
  const oldTop = oldList ? oldList.scrollTop : 0;
  if (follow.job !== show.id) { follow.job = show.id; follow.user = false; }
  box.replaceChildren(card);
  keepListPlace(box, show, oldTop);
}

/** After a redraw: put the Details list back where it was; until the user scrolls it, keep the
 * item being worked on in view. */
function keepListPlace(box, show, oldTop) {
  const list = box.querySelector(".job-items");
  if (!list || list.closest("[hidden]")) return;
  list.scrollTop = oldTop;
  if (follow.user || !show.current) return;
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
