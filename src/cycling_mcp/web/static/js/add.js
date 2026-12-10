// The add panel: pick foods and saved meals, adjust the amounts, log the plate.
// Opened from a meal on the day page, so the meal is already chosen. Nothing is
// written until the button at the bottom, and every number shown comes from
// `estimate_items` on the server: the page never adds food up.
import {
  announce, api, el, field, foodName, grams, hideToast, icon, kcal, num0, numberInput, numberOf, openForm, problem,
  slotPhrase, slotSelect, toast, toastLogged, wireValidation,
} from "./ui.js";
import { editFood } from "./views/foods.js";

/**
 * The plate survives closing the panel, so a stray click outside loses nothing.
 * A line is one of:
 *   {kind: "food", food, grams}
 *   {kind: "estimate", entry}             a free estimate, in log_food's shape
 *   {kind: "meal", meal, grams: [...]}    a saved meal, one amount per item
 */
let lines = [];
let app;
let base = { foods: [], recent: [], meals: [] };
let preview = null;

const $ = (id) => document.getElementById(id);
const slot = () => $("add-slot").value;
const positive = (value) => Number.isFinite(value) && value > 0;

export function initAdd(context) {
  app = context;
  $("add-dialog").querySelector('[data-slot="meal"]').append(
    Object.assign(slotSelect("add-slot", "breakfast"), { ariaLabel: "Repas" }),
  );
  $("add-slot").addEventListener("change", () => {
    drawList();
    drawPlate();
  });
  let timer;
  const search = $("add-search");
  search.addEventListener("input", () => {
    clearTimeout(timer);
    timer = setTimeout(drawList, 150);
  });
  // Keyboard path: type, Enter takes the first result, type the grams, Enter
  // comes back here, and Enter on the empty field logs the plate.
  search.addEventListener("keydown", async (event) => {
    if (event.key !== "Enter" || event.isComposing) return;
    event.preventDefault();
    clearTimeout(timer);
    if (!search.value.trim()) {
      if (lines.length) logPlate();
      return;
    }
    await drawList();
    $("add-list").querySelector("[data-pick]")?.click();
  });
}

export async function openAdd(forSlot) {
  $("add-slot").value = forSlot;
  $("add-search").value = "";
  $("add-list").replaceChildren();
  hideToast();
  $("add-dialog").showModal();
  // A touch keyboard would cover the very list this opens on.
  if (matchMedia("(pointer: fine)").matches) $("add-search").focus();
  else $("add-title").focus();
  await loadBase();
  drawPlate();
  await drawList();
}

async function loadBase() {
  const [foods, recent, meals] = await Promise.all([
    api("search_ingredients", { limit: 500 }),
    api("recent_foods", { until: app.state.date }),
    api("list_meals"),
  ]);
  base = {
    error: foods.ok ? null : foods.error,
    foods: foods.ok ? foods.matches : [],
    recent: recent.ok ? recent.foods : [],
    meals: meals.ok ? meals.meals : [],
  };
}

// ---- the list ---------------------------------------------------------------

const plain = (text) => text.normalize("NFD").replace(/\p{M}/gu, "").toLowerCase();

let listTurn = 0;
async function drawList() {
  const turn = ++listTurn;
  const text = $("add-search").value.trim();
  const own = (meal) => meal.default_for_slot === slot();
  const meals = base.meals
    .filter((meal) => !text || plain(meal.name).includes(plain(text)))
    .toSorted((a, b) => own(b) - own(a));
  const parts = [];
  if (base.error) parts.push(el("p", { class: "note warn" }, base.error));
  if (!text) {
    const recentIds = new Set(base.recent.map((food) => food.id));
    parts.push(
      group("Repas enregistrés", meals.map(mealOption)),
      group("Souvent", base.recent.map((food) => foodOption(food, food.last_grams))),
      group(recentIds.size ? "Autres aliments" : "Aliments",
        base.foods.filter((food) => !recentIds.has(food.id)).map((food) => foodOption(food))),
      freeEstimate(""),
    );
  } else {
    const found = await api("search_ingredients", { query: text, limit: 20 });
    if (turn !== listTurn) return; // a newer search has been typed since
    const foods = found.ok ? found.matches : [];
    const last = new Map(base.recent.map((food) => [food.id, food.last_grams]));
    if (!found.ok) parts.push(el("p", { class: "note warn" }, found.error));
    else if (!foods.length && !meals.length) parts.push(el("p", { class: "muted" }, `« ${text} » n'est pas dans votre base.`));
    parts.push(
      group("Repas enregistrés", meals.map(mealOption)),
      group("Aliments", foods.map((food) => foodOption(food, last.get(food.id)))),
      freeEstimate(text, !foods.length && !meals.length),
    );
  }
  $("add-list").replaceChildren(...parts.filter(Boolean));
}

function group(title, options) {
  if (!options.length) return null;
  return el("section", { class: "options" }, el("h2", {}, title), el("ul", { role: "list" }, options.map((o) => el("li", {}, o))));
}

function option(name, detail, onclick) {
  return el("button", { type: "button", class: "option", dataset: { pick: "" }, onclick },
    el("span", {}, name),
    el("span", { class: "muted num" }, detail),
    icon("plus"),
  );
}

function foodOption(food, lastGrams) {
  return option(foodName(food), `${num0(food.kcal_100g)} kcal/100 g`, () =>
    addLine({ kind: "food", food, grams: lastGrams ?? food.default_portion_g ?? 100 }));
}

function mealOption(meal) {
  return option(meal.name, kcal(meal.totals.kcal), () =>
    addLine({ kind: "meal", meal, grams: meal.items.map((item) => item.grams) }));
}

/** Food outside the base: a canteen, a restaurant, a birthday cake. */
function freeEstimate(text, open = false) {
  const label = el("input", { name: "label", required: true, value: text, placeholder: "Plat du jour à la cantine" });
  const form = el("form", { class: "stack", novalidate: true },
    field("Nom", label, { error: "Indiquez ce que c'était." }),
    el("div", { class: "grid-3" },
      field("Calories", numberInput("kcal", { max: 20000, required: true }), { error: "Une estimation suffit." }),
      field("Protéines (g)", numberInput("protein_g", { max: 500 })),
      field("Fibres (g)", numberInput("fiber_g", { max: 200 })),
    ),
    el("p", { class: "hint" }, "Laissez protéines et fibres vides si vous ne savez pas."),
    el("div", { class: "actions" },
      el("button", { type: "button", class: "link-button", onclick: () => askCoach(label.value.trim()) }, "Demander au coach"),
      el("button", { type: "submit" }, "Mettre dans l'assiette"),
    ),
  );
  const validate = wireValidation(form);
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    if (!validate()) return;
    const data = new FormData(form);
    const entry = { label: String(data.get("label")).trim(), kcal: numberOf(data, "kcal"), is_estimate: true };
    for (const key of ["protein_g", "fiber_g"]) {
      const value = numberOf(data, key);
      if (value !== undefined) entry[key] = value;
    }
    addLine({ kind: "estimate", entry });
  });
  return el("details", { class: "free", open },
    el("summary", {}, "Pas dans la liste ?"),
    el("p", { class: "muted" }, "Notez une estimation, ou ",
      el("button", { type: "button", class: "inline-link", onclick: () => createFood(label.value.trim()) }, "créez l'aliment"),
      " si vous le mangez souvent."),
    form,
  );
}

function createFood(name) {
  editFood(name ? { name } : null, async (stored) => {
    await loadBase();
    const food = base.foods.find((f) => f.name === stored.name);
    if (food) addLine({ kind: "food", food, grams: food.default_portion_g ?? 100 });
  }, { isNew: true });
}

function askCoach(label) {
  $("add-dialog").close();
  document.dispatchEvent(new CustomEvent("cuisine:ask", {
    detail: label
      ? `J'ai mangé ${label} ${slotPhrase(slot())}. Peux-tu estimer les calories, protéines et fibres, puis me proposer de le noter ?`
      : `J'ai mangé quelque chose qui n'est pas dans ma base ${slotPhrase(slot())}, aide-moi à l'estimer.`,
  }));
}

// ---- the plate --------------------------------------------------------------

function addLine(line) {
  lines.push(line);
  const search = $("add-search");
  const typed = search.value !== "";
  search.value = "";
  drawPlate();
  if (typed || line.kind === "estimate") drawList();
  const row = $("add-plate").querySelector(".plate-lines").lastElementChild;
  row.scrollIntoView({ block: "nearest" });
  announce(`${lineName(line)} dans l'assiette`);
  if (matchMedia("(pointer: fine)").matches) {
    const amount = row.querySelector("input");
    if (amount) {
      amount.focus();
      amount.select();
    } else search.focus();
  }
}

const lineName = (line) =>
  line.kind === "food" ? foodName(line.food) : line.kind === "meal" ? line.meal.name : line.entry.label;

/** A line as `log_food` entries; a saved meal is several, an amount of 0 is none. */
function entriesOf(line) {
  if (line.kind === "estimate") return [line.entry];
  if (line.kind === "food") return [{ ingredient: line.food.id, grams: line.grams }];
  return line.meal.items
    .map((item, index) => ({ ingredient: item.ingredient_id, grams: line.grams[index] }))
    .filter((entry) => entry.grams !== 0);
}

const amountsValid = (line) =>
  line.kind === "estimate" ||
  (line.kind === "food" ? positive(line.grams) : line.grams.every((g) => g === 0 || positive(g)) && line.grams.some(positive));

function drawPlate() {
  const box = $("add-plate");
  box.hidden = !lines.length;
  if (!lines.length) {
    box.replaceChildren();
    return;
  }
  const savable = lines.length > 1 && lines.every((line) => line.kind === "food");
  box.replaceChildren(
    el("ul", { class: "plate-lines", role: "list" }, lines.map(lineRow)),
    el("p", { class: "plate-total num", "aria-live": "polite" }),
    el("div", { class: "plate-actions" },
      savable ? el("button", { type: "button", class: "link-button", onclick: saveAsMeal }, "Garder comme repas") : "",
      el("button", { type: "button", class: "primary", dataset: { log: "" }, onclick: logPlate }, `Ajouter ${slotPhrase(slot())}`),
    ),
  );
  updatePreview();
}

function amountInput(value, label, onChange, step) {
  const input = el("input", { type: "text", inputmode: "decimal", value: String(value).replace(".", ","), "aria-label": label, autocomplete: "off" });
  const set = (next) => {
    onChange(next);
    const valid = next === 0 ? input.dataset.zero === "ok" : positive(next);
    input.setAttribute("aria-invalid", String(!valid));
    schedulePreview();
  };
  input.addEventListener("input", () => set(input.value.trim() === "" ? NaN : Number(input.value.trim().replace(",", "."))));
  input.addEventListener("keydown", (event) => {
    if (event.key !== "Enter") return;
    event.preventDefault();
    $("add-search").focus();
  });
  if (!step) return { input, node: el("span", { class: "amount" }, input, el("span", { class: "unit" }, "g")) };
  const nudge = (by) => {
    const current = Number(input.value.replace(",", ".")) || 0;
    const next = Math.round((current + by) * 10) / 10;
    if (next <= 0) return;
    input.value = String(next).replace(".", ",");
    set(next);
  };
  return {
    input,
    node: el("span", { class: "amount stepper" },
      el("button", { type: "button", "aria-label": `Moins de ${label}`, onclick: () => nudge(-step) }, icon("minus")),
      input,
      el("span", { class: "unit" }, "g"),
      el("button", { type: "button", "aria-label": `Plus de ${label}`, onclick: () => nudge(step) }, icon("plus")),
    ),
  };
}

function lineRow(line) {
  const name = lineName(line);
  const remove = el("button", {
    type: "button",
    class: "icon-button quiet",
    "aria-label": `Retirer ${name}`,
    onclick: () => {
      lines = lines.filter((other) => other !== line);
      drawPlate();
      if (matchMedia("(pointer: fine)").matches) $("add-search").focus();
    },
  }, icon("close"));
  const info = el("span", { class: "muted num", dataset: { info: "" } });
  if (line.kind === "food") {
    const { food } = line;
    const amount = amountInput(line.grams, name, (g) => (line.grams = g), food.default_portion_g ?? 10);
    const portion = food.default_portion_g ? `${food.portion_label ?? "1 portion"} = ${grams(food.default_portion_g)}` : "";
    return el("li", { class: "plate-line" }, el("span", { class: "what" }, el("strong", {}, name), info, portion ? el("span", { class: "muted" }, portion) : ""), amount.node, remove);
  }
  if (line.kind === "estimate") {
    return el("li", { class: "plate-line" }, el("span", { class: "what" }, el("strong", {}, name), info), el("span", { class: "chip" }, "estimation"), remove);
  }
  return el("li", { class: "plate-line" },
    el("span", { class: "what" }, el("strong", {}, name), info),
    remove,
    el("details", { open: line.open, ontoggle: (event) => (line.open = event.currentTarget.open) },
      el("summary", {}, "Ajuster"),
      el("ul", { role: "list" }, line.meal.items.map((item, index) => {
        const amount = amountInput(line.grams[index], item.name, (g) => (line.grams[index] = g));
        amount.input.dataset.zero = "ok";
        return el("li", {}, el("span", {}, item.name), amount.node);
      })),
      el("p", { class: "hint" }, "0 pour retirer un aliment, cette fois seulement."),
    ),
  );
}

/** Protein or fibre of a total, where an estimate that never stated it is unknown, not zero. */
function known(totals, key, unit) {
  if (!totals[`${key}_missing_entries`]) return ` · ${num0(totals[key])} ${unit}`;
  return totals[key] > 0 ? ` · au moins ${num0(totals[key])} ${unit}` : "";
}

let previewTimer;
let previewTurn = 0;
function schedulePreview() {
  preview = null;
  clearTimeout(previewTimer);
  previewTimer = setTimeout(updatePreview, 200);
}

/** Ask the server what the plate comes to. Resolves to the estimate, or null. */
async function updatePreview() {
  clearTimeout(previewTimer);
  const turn = ++previewTurn;
  const box = $("add-plate");
  const total = box.querySelector(".plate-total");
  const button = box.querySelector("[data-log]");
  if (!total) return null;
  const valid = lines.every(amountsValid);
  button.disabled = !valid;
  if (!valid) {
    preview = null;
    total.textContent = "Indiquez une quantité en grammes.";
    return null;
  }
  const ask = (items) => api("estimate_items", { items, date_str: app.state.date });
  // One call for the plate and one per line, so a saved meal gets its subtotal
  // from the server too.
  const [whole, ...each] = await Promise.all([ask(lines.flatMap(entriesOf)), ...lines.map((line) => ask(entriesOf(line)))]);
  if (turn !== previewTurn) return null;
  const refused = whole.ok ? whole.unresolved[0]?.error : whole.error;
  if (refused) {
    preview = null;
    button.disabled = true;
    total.textContent = refused;
    return null;
  }
  const infos = box.querySelectorAll("[data-info]");
  each.forEach((result, index) => {
    if (result.ok) infos[index].textContent = kcal(result.totals.kcal) + known(result.totals, "protein_g", "g prot.");
  });
  const after = whole.remaining_after;
  total.replaceChildren(
    el("strong", {}, kcal(whole.totals.kcal)),
    known(whole.totals, "protein_g", "g prot.") + known(whole.totals, "fiber_g", "g fibres"),
    after
      ? el("span", { class: "after" }, after.kcal >= 0
          ? `Il restera ${kcal(after.kcal)}${after.protein_g > 0 && !whole.totals.protein_g_missing_entries ? ` et ${num0(after.protein_g)} g de protéines` : ""}`
          : `${kcal(-after.kcal)} au-dessus de l'objectif`)
      : "",
  );
  preview = whole;
  return whole;
}

async function logPlate() {
  const button = $("add-plate").querySelector("[data-log]");
  if (button.disabled) return;
  button.disabled = true;
  // A refusal the server can foresee stops here, before anything is written.
  const estimate = preview ?? (await updatePreview());
  if (!estimate) return;
  button.disabled = true;
  const where = { log_date: app.state.date, slot: slot() };
  const entries = [];
  const failed = [];
  let reason = null;
  for (const line of lines.filter((l) => l.kind === "meal")) {
    const overrides = line.meal.items
      .map((item, index) => ({ ingredient: item.ingredient_id, grams: line.grams[index] }))
      .filter((o, index) => o.grams !== line.meal.items[index].grams);
    const result = await api("log_meal", { meal: line.meal.id, ...where, ...(overrides.length ? { overrides } : {}) });
    if (result.ok) entries.push(...result.entries);
    else {
      failed.push(line);
      reason ??= result.error;
    }
  }
  const rest = lines.filter((line) => line.kind !== "meal");
  if (rest.length) {
    const result = await api("log_food", { entries: rest.flatMap(entriesOf), ...where });
    reason ??= problem(result);
    entries.push(...(result.entries ?? []));
    const refused = result.ok ? (result.rejections ?? []).map((r) => rest[r.index]) : rest;
    failed.push(...refused);
  }
  const count = lines.length - failed.length;
  const name = count === 1 ? lineName(lines.find((line) => !failed.includes(line))) : `${count} aliments`;
  // What was refused stays on the plate, to fix and send again.
  lines = failed;
  if (entries.length) {
    toastLogged(`${name} ${slotPhrase(slot())}${failed.length ? "" : ` · ${kcal(estimate.totals.kcal)}`}`, entries);
    app.refresh();
  }
  if (failed.length) {
    drawPlate();
    $("add-plate").querySelector(".plate-total").textContent = reason;
    announce(reason);
    return;
  }
  drawPlate();
  $("add-dialog").close();
}

function saveAsMeal() {
  const items = lines.flatMap(entriesOf);
  openForm({
    title: "Garder comme repas",
    fields: [
      el("p", { class: "muted" }, "Vous pourrez l'ajouter d'un geste les prochains jours."),
      field("Nom", el("input", { name: "name", required: true, autofocus: true }), { error: "Donnez un nom au repas." }),
      field("Proposé au", slotSelect("meal-slot", slot())),
    ],
    onSubmit: async (data) => {
      const result = await api("save_meal", { name: data.get("name"), items, default_for_slot: data.get("slot") });
      if (result.ok) {
        toast(`« ${result.stored.name} » enregistré`);
        await loadBase();
        drawList();
      }
      return result;
    },
  });
}

/** One tap from the day page: log a saved meal as it stands. */
export async function logSavedMeal(meal, forSlot) {
  const result = await api("log_meal", { meal: meal.id, log_date: app.state.date, slot: forSlot });
  if (!result.ok) return toast(result.error);
  toastLogged(`${meal.name} ${slotPhrase(forSlot)} · ${kcal(result.totals.kcal)}`, result.entries);
  return app.refresh();
}

