// Cuisine — the shell: routing, the shown day and week, the weigh-in, and the panels.
import {
  addDays, announce, api, dayTitle, mondayOf, num1, numberOf, onDialogOpen, runUndo, toast, todayIso, wireValidation,
} from "./ui.js";
import { renderToday } from "./views/today.js";
import { renderWeek } from "./views/week.js";
import { renderFoods } from "./views/foods.js";
import { initAdd } from "./add.js";
import { initChat } from "./chat.js";

const VIEWS = { aujourdhui: renderToday, semaine: renderWeek, aliments: renderFoods };

/**
 * App state shared by the views. `date` is the day being looked at and `week`
 * the Monday of the week being looked at: browsing weeks must not move the day.
 */
export const state = { date: todayIso(), week: mondayOf(todayIso()), view: "aujourdhui" };
/** The day "today" meant when the page last looked. See initDateNav. */
let calendarDay = todayIso();

function showDate() {
  document.getElementById("h-aujourdhui").textContent = dayTitle(state.date);
  document.querySelector("[data-go-today]").hidden = state.date === todayIso();
}

export function setDate(iso) {
  state.date = iso;
  showDate();
  return refresh();
}

function sectionFor(view) {
  return document.querySelector(`[data-view="${view}"]`);
}

/** Re-render the current view in place (after a write, a date change, the chat). */
export async function refresh() {
  const section = sectionFor(state.view);
  await VIEWS[state.view](section.querySelector('[data-slot="body"]'), { state, refresh, setDate });
}

/** Show a view. `first` is the page load: no animation, which would hold the day back, and no focus move. */
export function navigate(view, { first = false } = {}) {
  if (!VIEWS[view]) view = "aujourdhui";
  const update = async () => {
    for (const section of document.querySelectorAll("[data-view]")) section.hidden = section.dataset.view !== view;
    for (const link of document.querySelectorAll("[data-route]")) {
      if (link.dataset.route === view) link.setAttribute("aria-current", "page");
      else link.removeAttribute("aria-current");
    }
    const changed = state.view !== view;
    state.view = view;
    if (changed && view === "semaine") state.week = mondayOf(state.date);
    await refresh();
    if (changed) scrollTo({ top: 0 });
  };
  const moveFocus = () => !first && sectionFor(view).querySelector("h1").focus({ preventScroll: true });
  const animate =
    !first &&
    document.startViewTransition &&
    !document.hidden &&
    !matchMedia("(prefers-reduced-motion: reduce)").matches;
  if (!animate) {
    update().then(moveFocus);
    return;
  }
  const transition = document.startViewTransition(update);
  // `ready` rejects when the animation is skipped (the tab went to the
  // background, say); the update itself still runs, so that is not an error.
  transition.ready.catch(() => {});
  // Focus moves once the new view is in place, so nothing is left focused inside
  // a section that has just been hidden.
  transition.finished.finally(moveFocus);
}

function routeFromHash() {
  return location.hash.replace(/^#\/?/, "").split("?")[0] || "aujourdhui";
}

function initDateNav() {
  showDate();
  for (const button of document.querySelectorAll("[data-day-step]")) {
    button.addEventListener("click", () => setDate(addDays(state.date, Number(button.dataset.dayStep))));
  }
  for (const button of document.querySelectorAll("[data-week-step]")) {
    button.addEventListener("click", () => {
      state.week = addDays(state.week, 7 * Number(button.dataset.weekStep));
      refresh();
    });
  }
  document.querySelector("[data-go-today]").addEventListener("click", () => setDate(todayIso()));
  // A tab left open overnight still shows yesterday, and the next breakfast would
  // be logged there. If it was showing "today", keep it on today.
  document.addEventListener("visibilitychange", () => {
    if (document.hidden || calendarDay === todayIso()) return;
    const followed = state.date === calendarDay;
    calendarDay = todayIso();
    if (followed) setDate(calendarDay);
    else showDate();
  });
}

function initWeight() {
  const dialog = document.getElementById("weight-dialog");
  const form = document.getElementById("weight-form");
  const error = form.querySelector("[data-form-error]");
  const validate = wireValidation(form);
  onDialogOpen(dialog, () => {
    form.reset();
    error.textContent = "";
    form.elements.effective_date.value = state.view === "aujourdhui" ? state.date : todayIso();
  });
  form.addEventListener("submit", async (event) => {
    if (event.submitter?.value !== "save") return; // Annuler: let method="dialog" close it.
    event.preventDefault();
    if (!validate()) return;
    const data = new FormData(form);
    const result = await api("log_weight", {
      value_kg: numberOf(data, "value_kg"),
      effective_date: data.get("effective_date"),
    });
    if (!result.ok) {
      error.textContent = result.error;
      announce(result.error);
      return;
    }
    dialog.close();
    toast(`Pesée enregistrée : ${num1(result.stored.value_kg)} kg`);
    refresh();
  });
}

/**
 * Invoker commands (`command`/`commandfor`) are Baseline since Dec 2025. Where a
 * browser predates them, wire the same buttons by hand rather than load a
 * polyfill from a CDN the page's CSP would refuse anyway.
 */
function invokerFallback() {
  if ("commandForElement" in HTMLButtonElement.prototype) return;
  document.addEventListener("click", (event) => {
    const button = event.target.closest("button[commandfor]");
    if (!button) return;
    const target = document.getElementById(button.getAttribute("commandfor"));
    const command = button.getAttribute("command");
    if (command === "show-modal") target.showModal();
    else if (command === "close") target.close();
  });
}

/** `closedby="any"` is not in Safari yet: add light dismiss where it is missing. */
function lightDismissFallback() {
  if ("closedBy" in HTMLDialogElement.prototype) return;
  const outside = (e, dialog) => {
    const r = dialog.getBoundingClientRect();
    return e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom;
  };
  for (const dialog of document.querySelectorAll('dialog[closedby="any"]')) {
    let pressedOutside = false;
    dialog.addEventListener("pointerdown", (e) => (pressedOutside = outside(e, dialog)));
    dialog.addEventListener("pointerup", (e) => pressedOutside && outside(e, dialog) && dialog.close());
  }
}

/**
 * Ctrl+Z (⌘Z on a Mac) undoes the last thing logged, the same as the toast's
 * Annuler button. Inside a text field it is left to the browser, which undoes
 * the typing — taking that away would be the surprise.
 */
function initUndo() {
  document.addEventListener("keydown", (event) => {
    if (event.key.toLowerCase() !== "z" || !(event.ctrlKey || event.metaKey) || event.shiftKey || event.altKey) return;
    if (event.target.closest?.("input, textarea, select, [contenteditable]")) return;
    event.preventDefault();
    runUndo();
  });
  // An undo deleted entries: whatever is on screen may be showing them.
  document.addEventListener("cuisine:changed", () => refresh());
}

function initServiceWorker() {
  // Service workers need a secure context: localhost or HTTPS. Over plain HTTP
  // on the LAN the app still works, it just cannot be installed or cache its shell.
  if (!("serviceWorker" in navigator) || !window.isSecureContext) return;
  navigator.serviceWorker.register("sw.js").catch(() => {});
}

invokerFallback();
lightDismissFallback();
initDateNav();
initWeight();
initAdd({ state, refresh });
initChat({ state, refresh });
initUndo();
initServiceWorker();
addEventListener("hashchange", () => navigate(routeFromHash()));
addEventListener("online", () => refresh());
navigate(routeFromHash(), { first: true });
