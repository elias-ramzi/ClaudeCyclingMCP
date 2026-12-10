// Shared helpers: the API call, formatting, dates, and small DOM utilities.
// Every string that came from the server reaches the DOM as a text node.

export const SLOTS = [
  ["breakfast", "Petit-déjeuner"],
  ["lunch", "Déjeuner"],
  ["snack", "Collation"],
  ["dinner", "Dîner"],
];
export const slotLabel = (slot) => Object.fromEntries(SLOTS)[slot] ?? slot;
/** Where an entry went, for a sentence: "au dîner", but "en collation". */
export const slotPhrase = (slot) => (slot === "snack" ? "en collation" : `au ${slotLabel(slot).toLowerCase()}`);

export const DAY_TYPES = {
  rest: "Repos",
  training: "Entraînement",
  big_session: "Grosse séance",
  race_eve: "Veille de course",
  race: "Course",
};

/** Call one operation. Resolves to the `{ok, ...}` result; never throws on a refusal. */
export async function api(op, body = {}) {
  let response;
  try {
    response = await fetch(`api/${op}`, {
      method: "POST",
      headers: { "content-type": "application/json", "x-cuisine": "1" },
      body: JSON.stringify(body),
      signal: AbortSignal.timeout(30_000),
    });
  } catch (error) {
    return { ok: false, error: navigator.onLine ? `Serveur injoignable (${error.name}).` : "Hors ligne." };
  }
  if (response.status === 401) {
    return { ok: false, error: "Session expirée : rouvrez l'adresse avec le jeton." };
  }
  try {
    return await response.json();
  } catch {
    return { ok: false, error: `Réponse illisible (HTTP ${response.status}).` };
  }
}

// ---- formatting -----------------------------------------------------------

const nf0 = new Intl.NumberFormat("fr-FR", { maximumFractionDigits: 0 });
const nf1 = new Intl.NumberFormat("fr-FR", { maximumFractionDigits: 1 });
export const kcal = (v) => (v == null ? "?" : `${nf0.format(v)} kcal`);
export const grams = (v) => (v == null ? "?" : `${nf1.format(v)} g`);
export const num0 = (v) => (v == null ? "?" : nf0.format(v));
export const num1 = (v) => (v == null ? "?" : nf1.format(v));
export const euros = (v) =>
  v == null ? "?" : new Intl.NumberFormat("fr-FR", { style: "currency", currency: "EUR" }).format(v);

export function macroLine(item) {
  const parts = [kcal(item.kcal), `${num1(item.protein_g)} g prot.`, `${num1(item.fiber_g)} g fibres`];
  return parts.join(" · ");
}

// ---- dates (the athlete's local calendar, never the server's) -------------

export function isoDate(date) {
  const pad = (n) => String(n).padStart(2, "0");
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}`;
}
export const todayIso = () => isoDate(new Date());
export function parseIso(iso) {
  const [y, m, d] = iso.split("-").map(Number);
  return new Date(y, m - 1, d);
}
export function addDays(iso, days) {
  const date = parseIso(iso);
  date.setDate(date.getDate() + days);
  return isoDate(date);
}
export function mondayOf(iso) {
  const date = parseIso(iso);
  const offset = (date.getDay() + 6) % 7;
  date.setDate(date.getDate() - offset);
  return isoDate(date);
}
const longDate = new Intl.DateTimeFormat("fr-FR", { weekday: "long", day: "numeric", month: "long" });
const shortDate = new Intl.DateTimeFormat("fr-FR", { weekday: "short", day: "numeric" });
const titleDate = new Intl.DateTimeFormat("fr-FR", { weekday: "short", day: "numeric", month: "short" });
/** "Aujourd'hui", "Hier", "Demain", else "Sam. 12 déc.", short enough for a phone's title. */
export function dayTitle(iso) {
  const today = todayIso();
  if (iso === today) return "Aujourd'hui";
  if (iso === addDays(today, -1)) return "Hier";
  if (iso === addDays(today, 1)) return "Demain";
  const text = titleDate.format(parseIso(iso));
  return text.charAt(0).toUpperCase() + text.slice(1);
}
export const shortDay = (iso) => shortDate.format(parseIso(iso));
const dayMonth = new Intl.DateTimeFormat("fr-FR", { day: "numeric", month: "short" });
/** "8 déc." */
export const dateLabel = (iso) => dayMonth.format(parseIso(iso));
export const fullDate = (iso) => longDate.format(parseIso(iso));
/** "7 – 13 décembre", "30 novembre – 6 décembre" */
export const rangeLabel = (start, end) =>
  new Intl.DateTimeFormat("fr-FR", { day: "numeric", month: "long" }).formatRange(parseIso(start), parseIso(end));

// ---- DOM ------------------------------------------------------------------

/** Build an element. Children are nodes or strings (always text nodes). */
export function el(tag, props = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(props)) {
    if (value == null || value === false) continue;
    if (key === "class") node.className = value;
    else if (key === "dataset") Object.assign(node.dataset, value);
    // Through CSSOM, never a style attribute: the page's CSP forbids inline styles.
    else if (key === "style") for (const [prop, v] of Object.entries(value)) node.style.setProperty(prop, v);
    else if (key.startsWith("on") && typeof value === "function") node.addEventListener(key.slice(2), value);
    else if (key in node && typeof value !== "string") node[key] = value;
    else node.setAttribute(key, value === true ? "" : value);
  }
  node.append(...children.flat().filter((c) => c != null && c !== false));
  return node;
}

/** An icon from the sprite in index.html. Decorative: the control carries the name. */
export function icon(name) {
  const ns = "http://www.w3.org/2000/svg";
  const svg = document.createElementNS(ns, "svg");
  const use = document.createElementNS(ns, "use");
  svg.setAttribute("class", "icon");
  svg.setAttribute("aria-hidden", "true");
  use.setAttribute("href", `#i-${name}`);
  svg.append(use);
  return svg;
}

/** Opens the weigh-in form, wherever a weight is shown. */
export function weighButton() {
  return el("button", { type: "button", command: "show-modal", commandfor: "weight-dialog" }, "Se peser");
}

/** A raw food says so, unless its own name already does: raw and cooked rice differ threefold. */
export const foodName = (food) =>
  food.state === "raw" && !/\bcrue?s?\b/i.test(food.name) ? `${food.name} (cru)` : food.name;

export function slotSelect(id, selected) {
  return el(
    "select",
    { id, name: "slot" },
    SLOTS.map(([value, label]) => el("option", { value, selected: value === selected }, label)),
  );
}

let toastTimer;
/**
 * A short message at the bottom of the screen. With `undo`, it carries an
 * "Annuler" button and stays longer; the same undo is what Ctrl/⌘+Z runs.
 */
export function toast(message, { undo } = {}) {
  const box = document.getElementById("toast");
  const children = [el("span", {}, message)];
  if (undo) {
    pendingUndo = { run: undo, expires: Date.now() + UNDO_WINDOW_MS };
    children.push(el("button", { type: "button", "aria-keyshortcuts": "Control+Z Meta+Z", onclick: runUndo }, "Annuler"));
  }
  box.replaceChildren(...children);
  if (!box.matches(":popover-open")) box.showPopover();
  hideToastLater(undo ? 6000 : 2600);
}

/** A dialog opening covers the toast, and makes its button unreachable. Ctrl+Z still works once it closes. */
export function hideToast() {
  const box = document.getElementById("toast");
  if (box.matches(":popover-open")) box.hidePopover();
}

function hideToastLater(ms) {
  const box = document.getElementById("toast");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => box.matches(":popover-open") && box.hidePopover(), ms);
}

// One level of undo, for the last thing logged. It expires so that a stray
// Ctrl+Z an hour later does not silently remove a meal nobody is looking at.
const UNDO_WINDOW_MS = 10 * 60 * 1000;
let pendingUndo = null;

/** Run the pending undo, if any. Returns whether there was one. */
export async function runUndo() {
  const undo = pendingUndo;
  pendingUndo = null;
  if (!undo || Date.now() > undo.expires) {
    toast("Rien à annuler.");
    return false;
  }
  await undo.run();
  return true;
}

/**
 * Toast a write that created log entries, with an undo that deletes exactly
 * those entries — by id, so nothing logged before or since is touched.
 */
export function toastLogged(message, entries) {
  const ids = (entries ?? []).map((entry) => entry.id).filter((id) => id != null);
  if (!ids.length) return toast(message);
  toast(message, {
    undo: async () => {
      const failures = [];
      for (const id of ids) {
        const result = await api("delete_log_entry", { entry_id: id });
        if (!result.ok) failures.push(result.error);
      }
      toast(failures.length ? `Annulation incomplète : ${failures[0]}` : `Annulé : ${message}`);
      document.dispatchEvent(new CustomEvent("cuisine:changed"));
    },
  });
}

let announceTimer;
export function announce(message) {
  const region = document.getElementById("announcer");
  clearTimeout(announceTimer);
  region.textContent = "";
  // A moment later, so it does not talk over whatever just took focus.
  announceTimer = setTimeout(() => (region.textContent = message), 150);
}

/** Keep aria-invalid and aria-describedby in step with :user-invalid on a form. */
export function wireValidation(form) {
  const sync = (field) => {
    const invalid = field.matches(":user-invalid");
    field.setAttribute("aria-invalid", String(invalid));
    const errorId = field.dataset.error;
    if (!errorId) return;
    const ids = (field.getAttribute("aria-describedby") || "").split(/\s+/).filter((id) => id && id !== errorId);
    if (invalid) ids.push(errorId);
    if (ids.length) field.setAttribute("aria-describedby", ids.join(" "));
    else field.removeAttribute("aria-describedby");
  };
  for (const type of ["blur", "change", "input"]) {
    form.addEventListener(type, (event) => event.target.matches?.("input, select, textarea") && sync(event.target), true);
  }
  return () => {
    for (const field of form.querySelectorAll("input, select, textarea")) sync(field);
    const first = form.querySelector(":invalid");
    first?.focus();
    return !first;
  };
}

/**
 * A one-off modal form. `fields` are nodes to put in it; `onSubmit(formData)`
 * resolves to a result: `{ok:false, error}` keeps the dialog open with the
 * message shown, anything else closes it.
 */
export function openForm({ title, fields, submitLabel = "Enregistrer", danger, onSubmit }) {
  const dialog = document.getElementById("form-dialog");
  const form = dialog.querySelector("form");
  dialog.querySelector("h1").textContent = title;
  dialog.querySelector('[data-slot="fields"]').replaceChildren(...fields);
  const error = form.querySelector("[data-form-error]");
  error.textContent = "";
  const submit = el("button", { type: "submit", class: "primary" }, submitLabel);
  const actions = [el("button", { type: "button", onclick: () => dialog.close() }, "Annuler")];
  if (danger) {
    actions.unshift(
      el("button", {
        type: "button",
        class: "danger",
        onclick: async (event) => {
          // Two steps in place of a browser confirm(): the button says what the
          // second press will do, and the dialog's Annuler is the way out.
          const button = event.currentTarget;
          if (danger.confirm && !button.dataset.armed) {
            button.dataset.armed = "true";
            button.textContent = danger.confirm;
            return;
          }
          const result = await danger.onClick();
          if (result?.ok === false) error.textContent = result.error;
          else dialog.close();
        },
      }, danger.label),
    );
  }
  actions.push(submit);
  dialog.querySelector('[data-slot="actions"]').replaceChildren(...actions);
  const validate = wireValidation(form);
  form.onsubmit = async (event) => {
    event.preventDefault();
    if (!validate()) return;
    submit.disabled = true;
    const result = await onSubmit(new FormData(form));
    submit.disabled = false;
    if (result?.ok === false) {
      error.textContent = result.error;
      announce(result.error);
      return;
    }
    dialog.close();
  };
  dialog.showModal();
  return dialog;
}

export function field(label, input, { hint, error } = {}) {
  const id = input.id || `f-${Math.random().toString(36).slice(2, 8)}`;
  input.id = id;
  const children = [el("label", { for: id }, label)];
  if (hint) children.push(el("span", { class: "hint" }, hint));
  children.push(input);
  if (error) {
    const errorId = `${id}-error`;
    input.dataset.error = errorId;
    children.push(el("span", { class: "error-msg", id: errorId }, error));
  }
  return el("div", { class: "field" }, children);
}

export function numberInput(name, { value, min = 0, max, step = "any", required = false } = {}) {
  return el("input", {
    name,
    type: "number",
    inputmode: "decimal",
    step,
    min,
    max,
    required,
    value: value ?? "",
  });
}

/** `FormData` value as a number, or undefined when empty. */
export function numberOf(data, name) {
  const raw = data.get(name);
  if (raw == null || String(raw).trim() === "") return undefined;
  return Number(String(raw).replace(",", "."));
}

/**
 * What went wrong with a write, or null. A bulk write (`log_food`,
 * `add_ingredients`, `confirm_targets`) answers `ok: true` and lists what it
 * refused under `rejections`, so `ok` alone would call a refused entry logged.
 */
export function problem(result) {
  if (!result.ok) return result.error;
  if (result.rejected) return result.rejections.map((r) => r.reason).join(" ");
  return null;
}

/**
 * Run `fn` each time a dialog opens. The dialog `toggle` event is too recent to
 * rely on everywhere, so watch the `open` attribute, which every opening path sets.
 */
export function onDialogOpen(dialog, fn) {
  new MutationObserver(() => dialog.open && fn()).observe(dialog, { attributes: true, attributeFilter: ["open"] });
}
