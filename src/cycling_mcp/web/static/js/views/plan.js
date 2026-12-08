// Estimer un repas: build a plate, see the subtraction, then log it or keep it.
// Every number comes from `estimate_items` on the server; nothing is summed here.
import {
  api, el, field, kcal, macroLine, num0, openForm, problem, slotPhrase, slotSelect, toast, toastLogged,
} from "../ui.js";

/** The draft plate survives navigation within the page, not a reload. */
const draft = { rows: [{ name: "", grams: "" }] };
let estimateTimer;
let suggestions;

export async function renderPlan(root, { state, refresh }) {
  suggestions = await loadSuggestions();
  const list = el("datalist", { id: "food-names" }, suggestions.names.map((name) => el("option", { value: name })));
  const rows = el("div", { class: "stack" });
  const result = el("div", { class: "stack", "aria-live": "polite" });
  const slot = slotSelect("plan-slot", "dinner");

  const builder = el("section", { class: "card", "aria-labelledby": "plan-builder-h" },
    el("h2", { id: "plan-builder-h" }, "L'assiette"),
    el("p", { class: "muted" }, "Un aliment de la base par ligne, avec son poids. Pour un plat hors base, écrivez « 450 kcal » dans le poids."),
    list,
    rows,
    el("div", { class: "row" },
      el("button", { type: "button", onclick: () => { draft.rows.push({ name: "", grams: "" }); draw(); } }, "＋ Ligne"),
      el("button", { type: "button", class: "link-button", onclick: () => { draft.rows = [{ name: "", grams: "" }]; draw(); } }, "Vider"),
    ),
    result,
    el("div", { class: "grid-2" }, field("Repas", slot)),
    el("div", { class: "actions" },
      el("button", { type: "button", onclick: () => askCoach(state) }, "Demander au coach"),
      el("button", { type: "button", onclick: () => saveAsMeal() }, "Enregistrer comme repas"),
      el("button", { type: "button", class: "primary", onclick: () => logPlate(state, slot.value, refresh) }, "Loguer ce repas"),
    ),
  );

  function draw() {
    rows.replaceChildren(...draft.rows.map((row, index) => rowEditor(row, index, schedule, draw)));
    schedule();
  }
  function schedule() {
    clearTimeout(estimateTimer);
    estimateTimer = setTimeout(() => estimate(state, result, rows), 250);
  }

  root.replaceChildren(builder, await ideasCard(state, draw));
  draw();
}

function rowEditor(row, index, schedule, draw) {
  const name = el("input", {
    list: "food-names",
    value: row.name,
    placeholder: "riz cuit",
    "aria-label": `Aliment ${index + 1}`,
    autocomplete: "off",
  });
  const amount = el("input", {
    value: row.grams,
    inputmode: "decimal",
    placeholder: "g",
    "aria-label": `Poids en grammes, ligne ${index + 1}`,
  });
  name.addEventListener("input", () => { row.name = name.value; schedule(); });
  amount.addEventListener("input", () => { row.grams = amount.value; schedule(); });
  return el("div", { class: "builder-row", dataset: { index } },
    name,
    amount,
    el("button", {
      type: "button",
      class: "icon-button",
      "aria-label": `Retirer la ligne ${index + 1}`,
      onclick: () => { draft.rows.splice(index, 1); if (!draft.rows.length) draft.rows.push({ name: "", grams: "" }); draw(); },
    }, "✕"),
    el("span", { class: "problem", dataset: { problem: index } }),
  );
}

/** The rows as `log_food` entries. "450 kcal" in the amount makes a free estimate. */
function entries() {
  const out = [];
  for (const [index, row] of draft.rows.entries()) {
    const name = row.name.trim();
    const amount = String(row.grams).trim().replace(",", ".");
    if (!name) continue;
    const kcalMatch = amount.match(/^(\d+(?:\.\d+)?)\s*kcal$/i);
    if (kcalMatch) out.push({ index, entry: { label: name, kcal: Number(kcalMatch[1]), is_estimate: true } });
    else out.push({ index, entry: { ingredient: name, grams: amount === "" ? undefined : Number(amount) } });
  }
  return out;
}

async function estimate(state, target, rowsBox) {
  const items = entries();
  for (const node of rowsBox.querySelectorAll("[data-problem]")) node.textContent = "";
  if (!items.length) {
    target.replaceChildren();
    return;
  }
  const result = await api("estimate_items", { items: items.map((i) => i.entry), date_str: state.date });
  if (!result.ok) {
    target.replaceChildren(el("p", { class: "note warn" }, result.error));
    return;
  }
  for (const miss of result.unresolved) {
    const row = items[miss.index];
    const node = rowsBox.querySelector(`[data-problem="${row.index}"]`);
    if (node) node.textContent = miss.error;
  }
  target.replaceChildren(subtraction(result), ...(result.warnings ?? []).map((w) => el("p", { class: "note warn" }, w)));
}

function subtraction(result) {
  const t = result.totals;
  const before = result.remaining_before;
  const after = result.remaining_after;
  const cell = (value, unit, cls = "") => el("span", { class: `num ${cls}${value < 0 ? " neg" : ""}` }, `${num0(value)} ${unit}`);
  const grid = el("div", { class: "subtraction", role: "table", "aria-label": "Reste avant et après ce repas" },
    el("span", {}), el("span", { class: "head" }, "kcal"), el("span", { class: "head" }, "protéines"), el("span", { class: "head" }, "fibres"),
  );
  if (before) {
    grid.append(el("span", {}, "Reste"), cell(before.kcal, ""), cell(before.protein_g, "g"), cell(before.fiber_g, "g"));
  }
  grid.append(el("span", {}, "Ce repas"), cell(t.kcal, ""), cell(t.protein_g, "g"), cell(t.fiber_g, "g"));
  if (after) {
    grid.append(el("span", {}, "Après"), cell(after.kcal, "", "after"), cell(after.protein_g, "g", "after"), cell(after.fiber_g, "g", "after"));
  }
  const notes = [];
  if (!before) notes.push(el("p", { class: "note" }, "Pas d'objectifs pour ce jour : calculez-les dans « Jour » pour voir ce qu'il reste."));
  if (t.protein_g_missing_entries) notes.push(el("p", { class: "note" }, "Protéines inconnues pour une estimation : le reste après est surestimé d'autant."));
  return el("div", { class: "stack" }, grid, ...notes);
}

async function logPlate(state, slot, refresh) {
  const items = entries().map((i) => i.entry);
  if (!items.length) return toast("L'assiette est vide.");
  const result = await api("log_food", { entries: items, log_date: state.date, slot });
  const message = problem(result);
  if (message && !result.logged) return toast(message);
  toastLogged(
    `${result.logged} aliment(s) logué(s) ${slotPhrase(slot)}${message ? ` — refusé : ${message}` : ""}`,
    result.entries,
  );
  draft.rows = [{ name: "", grams: "" }];
  location.hash = "#/aujourdhui";
}

function saveAsMeal() {
  const items = entries().map((i) => i.entry).filter((e) => !e.is_estimate);
  if (!items.length) return toast("Un repas enregistré ne contient que des aliments de la base.");
  openForm({
    title: "Enregistrer comme repas",
    fields: [
      field("Nom du repas", el("input", { name: "name", required: true, autofocus: true }), { error: "donnez un nom au repas." }),
      field("Repas par défaut", slotSelect("meal-slot", "dinner")),
    ],
    onSubmit: async (data) => {
      const result = await api("save_meal", { name: data.get("name"), items, default_for_slot: data.get("slot") });
      if (result.ok) toast(`« ${result.stored.name} » enregistré — ${kcal(result.stored.totals.kcal)}`);
      return result;
    },
  });
}

function askCoach(state) {
  const plate = entries().map(({ entry }) =>
    entry.is_estimate ? `${entry.label} (~${entry.kcal} kcal)` : `${entry.ingredient} ${entry.grams ?? "?"} g`,
  );
  const detail = plate.length
    ? `Je pense manger : ${plate.join(", ")}. Est-ce que ça rentre dans ma journée du ${state.date} ? Qu'est-ce que tu ajusterais ?`
    : `Qu'est-ce que je pourrais manger ce soir avec ce qu'il me reste le ${state.date} ?`;
  document.dispatchEvent(new CustomEvent("cuisine:ask", { detail }));
}

async function loadSuggestions() {
  const [foods, meals] = await Promise.all([api("search_ingredients", { limit: 500 }), api("list_meals")]);
  return {
    names: foods.ok ? foods.matches.map((f) => f.name) : [],
    meals: meals.ok ? meals.meals : [],
  };
}

/** Saved meals that fit what is left: within the calories, most protein first. */
async function ideasCard(state, draw) {
  const card = el("section", { class: "card", "aria-labelledby": "plan-ideas-h" }, el("h2", { id: "plan-ideas-h" }, "Idées parmi vos repas"));
  const day = await api("day_summary", { date_str: state.date });
  const left = day.ok ? day.remaining : null;
  if (!suggestions.meals.length) {
    card.append(el("p", { class: "muted" }, "Aucun repas enregistré pour l'instant."));
    return card;
  }
  const ranked = suggestions.meals
    .map((meal) => ({ meal, fits: !left || meal.totals.kcal <= left.kcal }))
    .toSorted((a, b) => b.fits - a.fits || b.meal.totals.protein_g - a.meal.totals.protein_g);
  if (left) card.append(el("p", { class: "muted num" }, `Il reste ${kcal(left.kcal)} et ${num0(left.protein_g)} g de protéines.`));
  card.append(el("div", { class: "results" }, ranked.map(({ meal, fits }) => el("div", { class: "result" },
    el("span", {},
      el("strong", {}, meal.name), " ", fits ? "" : el("span", { class: "chip estimate" }, "dépasse"),
      el("br"), el("span", { class: "muted num" }, macroLine(meal.totals)),
    ),
    el("button", {
      type: "button",
      onclick: () => {
        draft.rows = meal.items.map((item) => ({ name: item.name, grams: String(item.grams) }));
        draw();
        document.getElementById("plan-builder-h").scrollIntoView({ behavior: "smooth" });
      },
    }, "Composer"),
  ))));
  return card;
}

