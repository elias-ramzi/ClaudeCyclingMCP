// Ajouter: log from the food base, a saved meal, or a free estimate.
import {
  api, el, field, grams, kcal, macroLine, numberInput, numberOf, openForm, slotForNow,
  slotPhrase, slotSelect, toast, toastLogged, wireValidation, announce, problem,
} from "../ui.js";

let searchTimer;
let searchController;

export async function renderAdd(root, { state, refresh }) {
  const slot = slotSelect("add-slot", slotForNow());
  const query = el("input", {
    id: "add-search",
    type: "search",
    placeholder: "skyr, riz cuit, banane…",
    autocomplete: "off",
    enterkeyhint: "search",
  });
  const results = el("div", { class: "results", role: "list", "aria-live": "polite" });
  const search = el("section", { class: "card", "aria-labelledby": "add-search-h" },
    el("h2", { id: "add-search-h" }, "Depuis la base"),
    el("div", { class: "grid-2" }, field("Chercher un aliment", query), field("Repas", slot)),
    results,
  );

  const runSearch = async () => {
    searchController?.abort();
    searchController = new AbortController();
    const text = query.value.trim();
    if (!text) {
      results.replaceChildren();
      return;
    }
    const found = await api("search_ingredients", { query: text, limit: 12 });
    if (!found.ok) {
      results.replaceChildren(el("p", { class: "note warn" }, found.error));
      return;
    }
    if (!found.matches.length) {
      results.replaceChildren(
        el("p", { class: "muted" }, `Rien de stocké pour « ${text} ». `,
          el("a", { href: "#/aliments", onclick: () => sessionStorage.setItem("cuisine.newFood", text) }, "L'ajouter à la base"),
          " ou l'estimer ci-dessous."),
      );
      return;
    }
    results.replaceChildren(...found.matches.map((ingredient) => resultRow(ingredient, slot, state, refresh)));
  };
  query.addEventListener("input", () => {
    clearTimeout(searchTimer);
    searchTimer = setTimeout(runSearch, 180);
  });

  root.replaceChildren(search, await mealsCard(slot, state, refresh), estimateCard(slot, state, refresh));
}

function resultRow(ingredient, slotInput, state, refresh) {
  const panelId = `qty-${ingredient.id}`;
  const usePortions = ingredient.default_portion_g != null;
  const button = el("button", { type: "button", class: "result", "aria-expanded": "false", "aria-controls": panelId },
    el("span", {}, el("strong", {}, ingredient.name),
      ingredient.state === "raw" ? el("span", { class: "chip" }, " cru") : "",
    ),
    el("span", { class: "muted num" }, `${kcal(ingredient.kcal_100g)} / 100 g`),
  );
  const amount = numberInput(usePortions ? "portions" : "grams", {
    value: usePortions ? 1 : 100,
    min: usePortions ? 0.25 : 1,
    max: usePortions ? 100 : 5000,
    required: true,
  });
  const preview = el("p", { class: "muted num", "aria-live": "polite" });
  const form = el("form", { class: "stack", id: panelId, hidden: true, novalidate: true },
    field(
      usePortions ? `Portions (${ingredient.portion_label ?? grams(ingredient.default_portion_g)})` : "Quantité (g)",
      amount,
      { error: "une quantité supérieure à zéro." },
    ),
    preview,
    el("div", { class: "actions" }, el("button", { type: "submit", class: "primary" }, "Ajouter")),
  );
  const validate = wireValidation(form);
  const entry = () => ({ ingredient: ingredient.id, [amount.name]: numberOf(new FormData(form), amount.name) });
  const updatePreview = async () => {
    if (!amount.checkValidity()) return;
    const result = await api("estimate_items", { items: [entry()], date_str: state.date });
    if (!result.ok || !result.items.length) return;
    const after = result.remaining_after;
    preview.textContent = macroLine(result.items[0]) + (after ? ` → il restera ${kcal(after.kcal)}` : "");
  };
  amount.addEventListener("input", updatePreview);
  button.addEventListener("click", () => {
    const open = button.getAttribute("aria-expanded") === "true";
    button.setAttribute("aria-expanded", String(!open));
    form.hidden = open;
    if (!open) {
      amount.focus();
      amount.select();
      updatePreview();
    }
  });
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (!validate()) return;
    const result = await api("log_food", { entries: [entry()], log_date: state.date, slot: slotInput.value });
    const message = problem(result);
    if (message) {
      preview.textContent = message;
      announce(message);
      return;
    }
    const logged = result.entries[0];
    // Warnings ride in the same toast: a second toast would replace this one
    // and take its Annuler button with it.
    const warnings = (result.warnings ?? []).join(" · ");
    toastLogged(
      `${logged.label} ajouté — ${kcal(logged.kcal)} ${slotPhrase(logged.slot)}${warnings ? ` · ${warnings}` : ""}`,
      result.entries,
    );
    form.hidden = true;
    button.setAttribute("aria-expanded", "false");
  });
  return el("div", { role: "listitem", class: "stack" }, button, form);
}

async function mealsCard(slotInput, state, refresh) {
  const card = el("section", { class: "card", "aria-labelledby": "add-meals-h" }, el("h2", { id: "add-meals-h" }, "Repas enregistrés"));
  const result = await api("list_meals");
  if (!result.ok) {
    card.append(el("p", { class: "note warn" }, result.error));
    return card;
  }
  if (!result.meals.length) {
    card.append(el("p", { class: "muted" }, "Aucun repas enregistré. Composez-en un dans « Estimer ».") );
    return card;
  }
  const slot = slotInput.value;
  const meals = result.meals.toSorted((a, b) => (b.default_for_slot === slot) - (a.default_for_slot === slot));
  card.append(el("div", { class: "results" }, meals.map((meal) => el("div", { class: "result" },
    el("span", {}, el("strong", {}, meal.name), el("br"), el("span", { class: "muted num" }, macroLine(meal.totals))),
    el("span", { class: "row" },
      el("button", { type: "button", onclick: () => adjustMeal(meal, slotInput, state) }, "Ajuster"),
      // A meal saved for a slot logs there, whatever the time-of-day picker says:
      // a breakfast logged at 8 pm is still breakfast. The button says where, so
      // the one tap is never a surprise; Ajuster picks another slot for once.
      meal.default_for_slot
        ? el("button", { type: "button", class: "primary", onclick: () => logMeal(meal, meal.default_for_slot, state) }, `Loguer ${slotPhrase(meal.default_for_slot)}`)
        : el("button", { type: "button", class: "primary", onclick: () => logMeal(meal, slotInput.value, state) }, "Loguer"),
    ),
  ))));
  return card;
}

async function logMeal(meal, slot, state, overrides) {
  const result = await api("log_meal", { meal: meal.id, log_date: state.date, slot, ...(overrides ? { overrides } : {}) });
  if (result.ok) toastLogged(`${meal.name} ajouté — ${kcal(result.totals.kcal)} ${slotPhrase(slot)}`, result.entries);
  else toast(result.error);
  return result;
}

function adjustMeal(meal, slotInput, state) {
  openForm({
    title: `Ajuster « ${meal.name} »`,
    submitLabel: "Loguer",
    fields: [
      el("p", { class: "muted" }, "Mettez 0 pour retirer un ingrédient aujourd'hui."),
      ...meal.items.map((item, index) => field(`${item.name} (g)`, numberInput(`g${index}`, { value: item.grams, max: 5000, required: true }))),
      field("Repas", slotSelect("adjust-slot", meal.default_for_slot ?? slotInput.value)),
    ],
    onSubmit: async (data) => {
      const overrides = meal.items
        .map((item, index) => ({ ingredient: item.ingredient_id, grams: numberOf(data, `g${index}`) }))
        .filter((o, index) => o.grams !== meal.items[index].grams);
      return logMeal(meal, data.get("slot"), state, overrides.length ? overrides : undefined);
    },
  });
}

function estimateCard(slotInput, state) {
  const form = el("form", { class: "stack", novalidate: true },
    field("Ce que c'était", el("input", { name: "label", required: true, placeholder: "Plat du jour à la cantine" }),
      { error: "décrivez ce qui a été mangé." }),
    el("div", { class: "grid-2" },
      field("Calories (kcal)", numberInput("kcal", { max: 20000, step: 1, required: true }), { error: "une estimation en kcal." }),
      field("Protéines (g)", numberInput("protein_g", { max: 500 }), { hint: "Vide si inconnu (≠ 0)" }),
      field("Fibres (g)", numberInput("fiber_g", { max: 200 }), { hint: "Vide si inconnu" }),
    ),
    el("p", { class: "form-error", "data-form-error": true }),
    el("div", { class: "actions" },
      el("button", { type: "button", onclick: () => askCoach(form) }, "Demander au coach"),
      el("button", { type: "submit", class: "primary" }, "Ajouter l'estimation"),
    ),
  );
  const validate = wireValidation(form);
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (!validate()) return;
    const data = new FormData(form);
    const entry = { label: data.get("label"), kcal: numberOf(data, "kcal"), is_estimate: true };
    for (const key of ["protein_g", "fiber_g"]) {
      const value = numberOf(data, key);
      if (value !== undefined) entry[key] = value;
    }
    const result = await api("log_food", { entries: [entry], log_date: state.date, slot: slotInput.value });
    const error = form.querySelector("[data-form-error]");
    if (problem(result)) {
      error.textContent = problem(result);
      announce(error.textContent);
      return;
    }
    error.textContent = "";
    form.reset();
    toastLogged(`Estimation ajoutée — ${kcal(entry.kcal)} ${slotPhrase(slotInput.value)}`, result.entries);
  });
  return el("section", { class: "card", "aria-labelledby": "add-estimate-h" },
    el("h2", { id: "add-estimate-h" }, "Hors de la base : une estimation"),
    el("p", { class: "muted" }, "Restaurant, cantine, gâteau d'anniversaire : notez une estimation, elle sera signalée comme approximative."),
    form,
  );
}

function askCoach(form) {
  const label = new FormData(form).get("label")?.toString().trim();
  document.dispatchEvent(new CustomEvent("cuisine:ask", {
    detail: label
      ? `Peux-tu estimer les calories, protéines et fibres de : ${label} ? Propose ensuite de le loguer.`
      : "J'ai mangé quelque chose qui n'est pas dans ma base, aide-moi à l'estimer.",
  }));
}
