// Cuisine — the shell: routing, the shown date, the weigh-in, and the chat.
import { addDays, api, dayTitle, todayIso, toast, wireValidation, numberOf, announce, onDialogOpen, num1, runUndo } from "./ui.js";
import { renderToday } from "./views/today.js";
import { renderAdd } from "./views/add.js";
import { renderPlan } from "./views/plan.js";
import { renderWeek } from "./views/week.js";
import { renderFoods } from "./views/foods.js";
import { initChat } from "./chat.js";

const VIEWS = {
  aujourdhui: renderToday,
  ajouter: renderAdd,
  diner: renderPlan,
  semaine: renderWeek,
  aliments: renderFoods,
};

/** App state shared by the views. `date` is the day being looked at. */
export const state = {
  date: sessionStorageGet("cuisine.date") ?? todayIso(),
  view: "aujourdhui",
};

function sessionStorageGet(key) {
  try {
    const value = sessionStorage.getItem(key);
    // A date left over from yesterday's tab would open on the wrong day.
    return value && value >= addDays(todayIso(), -60) ? value : null;
  } catch {
    return null;
  }
}

export function setDate(iso) {
  state.date = iso;
  try {
    sessionStorage.setItem("cuisine.date", iso);
  } catch {
    /* storage may be unavailable; the date still works for this page */
  }
  document.getElementById("date-label").textContent = dayTitle(iso);
  refresh();
}

function sectionFor(view) {
  return document.querySelector(`[data-view="${view}"]`);
}

/** Re-render the current view in place (after a write, a date change, the chat). */
export async function refresh() {
  const section = sectionFor(state.view);
  await VIEWS[state.view](section.querySelector('[data-slot="body"]'), { state, refresh, navigate, setDate });
}

export function navigate(view, { focus = true } = {}) {
  if (!VIEWS[view]) view = "aujourdhui";
  const update = async () => {
    for (const section of document.querySelectorAll("[data-view]")) section.hidden = section.dataset.view !== view;
    for (const link of document.querySelectorAll("[data-route]")) {
      if (link.dataset.route === view) link.setAttribute("aria-current", "page");
      else link.removeAttribute("aria-current");
    }
    const changed = state.view !== view;
    state.view = view;
    await refresh();
    if (changed) scrollTo({ top: 0 });
  };
  const moveFocus = () => focus && sectionFor(view).querySelector("h1").focus({ preventScroll: true });
  const animate =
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
  document.getElementById("date-label").textContent = dayTitle(state.date);
  for (const button of document.querySelectorAll("[data-day-step]")) {
    button.addEventListener("click", () => setDate(addDays(state.date, Number(button.dataset.dayStep))));
  }
  document.querySelector("[data-go-today]").addEventListener("click", () => setDate(todayIso()));
}

function initWeight() {
  const dialog = document.getElementById("weight-dialog");
  const form = document.getElementById("weight-form");
  const error = form.querySelector("[data-form-error]");
  const validate = wireValidation(form);
  onDialogOpen(dialog, () => {
    form.reset();
    error.textContent = "";
    form.elements.effective_date.value = state.date;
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
initChat({ state, refresh });
initUndo();
initServiceWorker();
addEventListener("hashchange", () => navigate(routeFromHash()));
addEventListener("online", () => refresh());
navigate(routeFromHash(), { focus: false });
