// Aliments: the food base and the saved meals, edited in place.
import {
  api, el, field, kcal, macroLine, numberInput, numberOf, openForm, problem, slotLabel, slotSelect, toast,
} from "../ui.js";

const NUMBER_FIELDS = [
  ["kcal_100g", "Calories / 100 g", { max: 900, required: true, step: "any" }],
  ["protein_100g", "Protéines / 100 g", { max: 100, required: true }],
  ["fiber_100g", "Fibres / 100 g", { max: 100, required: true }],
  ["carbs_100g", "Glucides / 100 g", { max: 100 }],
  ["fat_100g", "Lipides / 100 g", { max: 100 }],
  ["default_portion_g", "Portion par défaut (g)", { max: 5000 }],
  ["package_price", "Prix du paquet (€)", { max: 1000 }],
  ["package_weight_g", "Poids du paquet (g)", { max: 100000 }],
];

let filterTimer;

export async function renderFoods(root, { refresh }) {
  const [foods, meals] = await Promise.all([api("search_ingredients", { limit: 1000 }), api("list_meals")]);
  if (!foods.ok) {
    root.replaceChildren(el("p", { class: "note warn" }, foods.error));
    return;
  }
  const filter = el("input", { type: "search", placeholder: "Filtrer", "aria-label": "Filtrer les aliments" });
  const list = el("div", { class: "results", role: "list" });
  const draw = async () => {
    const text = filter.value.trim();
    const rows = text ? (await api("search_ingredients", { query: text, limit: 200 })).matches ?? [] : foods.matches;
    list.replaceChildren(...rows.map((food) => el("button", {
      type: "button",
      class: "result",
      role: "listitem",
      onclick: () => editFood(food, refresh),
    },
      el("span", {}, el("strong", {}, food.name), food.aliases?.length ? el("span", { class: "muted" }, ` (${food.aliases.join(", ")})`) : ""),
      el("span", { class: "muted num" }, `${kcal(food.kcal_100g)} · ${food.protein_100g} g prot.`),
    )));
    if (!rows.length) list.append(el("p", { class: "muted" }, "Aucun aliment."));
  };
  filter.addEventListener("input", () => {
    clearTimeout(filterTimer);
    filterTimer = setTimeout(draw, 180);
  });

  const foodsCard = el("section", { class: "card", "aria-labelledby": "foods-h" },
    el("header", {},
      el("h2", { id: "foods-h" }, `La base (${foods.stored})`),
      el("button", { type: "button", class: "primary", onclick: () => editFood(null, refresh) }, "＋ Aliment"),
    ),
    filter,
    list,
  );
  root.replaceChildren(foodsCard, mealsCard(meals, refresh));
  await draw();

  // Arriving from "L'ajouter à la base" in Ajouter: open the form with the name.
  let pending = null;
  try {
    pending = sessionStorage.getItem("cuisine.newFood");
    sessionStorage.removeItem("cuisine.newFood");
  } catch {
    /* no storage, no prefill */
  }
  if (pending) editFood({ name: pending }, refresh, { isNew: true });
}

function editFood(food, refresh, { isNew = !food?.id } = {}) {
  const values = food ?? {};
  const name = el("input", { name: "name", required: true, value: values.name ?? "", autofocus: true });
  const aliases = el("input", { name: "aliases", value: (values.aliases ?? []).join(", ") });
  const state = el("select", { name: "state" },
    [["as_sold", "Tel que vendu"], ["cooked", "Cuit"], ["raw", "Cru"]].map(([v, l]) => el("option", { value: v, selected: (values.state ?? "as_sold") === v }, l)),
  );
  const fields = [
    field("Nom", name, { error: "un nom est nécessaire." }),
    field("Autres noms", aliases, { hint: "Séparés par des virgules : ce que vous tapez ou dites pour cet aliment." }),
    field("État", state),
    el("div", { class: "grid-2" }, NUMBER_FIELDS.map(([key, label, opts]) =>
      field(label, numberInput(key, { value: values[key], ...opts }), opts.required ? { error: "obligatoire, sans unité." } : {}),
    )),
    field("Portion (libellé)", el("input", { name: "portion_label", value: values.portion_label ?? "", placeholder: "1 pot" })),
    el("label", { class: "row" },
      el("input", { type: "checkbox", name: "counts_toward_protein", checked: values.counts_toward_protein ?? true, class: "", style: { "inline-size": "auto", "min-block-size": "auto" } }),
      "Compte dans les protéines (décochez pour le collagène et autres protéines incomplètes)",
    ),
  ];
  const collect = (data) => {
    const item = { name: String(data.get("name")).trim(), state: data.get("state"), counts_toward_protein: data.get("counts_toward_protein") === "on" };
    const aliasList = String(data.get("aliases") ?? "").split(",").map((a) => a.trim()).filter(Boolean);
    if (aliasList.length) item.aliases = aliasList;
    const label = String(data.get("portion_label") ?? "").trim();
    if (label) item.portion_label = label;
    for (const [key] of NUMBER_FIELDS) {
      const value = numberOf(data, key);
      if (value !== undefined) item[key] = value;
    }
    return item;
  };
  openForm({
    title: isNew ? "Nouvel aliment" : values.name,
    fields,
    danger: isNew ? null : {
      label: "Supprimer",
      onClick: async () => {
        if (!confirm(`Supprimer « ${values.name} » de la base ?`)) return { ok: true };
        const result = await api("delete_ingredient", { ingredient_id: values.id });
        if (result.ok) {
          toast(`${values.name} supprimé`);
          refresh();
        }
        return result;
      },
    },
    onSubmit: async (data) => {
      const item = collect(data);
      let result;
      if (isNew) {
        result = await api("add_ingredients", { items: [item] });
      } else {
        const { name: newName, ...changes } = item;
        const clear = [];
        for (const [key] of NUMBER_FIELDS) if (!(key in changes) && values[key] != null) clear.push(key);
        if (!changes.aliases && values.aliases?.length) clear.push("aliases");
        if (!changes.portion_label && values.portion_label) clear.push("portion_label");
        result = await api("update_ingredient", {
          ingredient_id: values.id,
          ...(newName !== values.name ? { new_name: newName } : {}),
          ...(clear.length ? { clear } : {}),
          ...changes,
        });
      }
      const message = problem(result);
      if (message) return { ok: false, error: message };
      toast(isNew ? `${item.name} ajouté à la base` : "Enregistré");
      refresh();
      return result;
    },
  });
}

function mealsCard(meals, refresh) {
  const card = el("section", { class: "card", "aria-labelledby": "meals-h" }, el("h2", { id: "meals-h" }, "Repas enregistrés"));
  if (!meals.ok) {
    card.append(el("p", { class: "note warn" }, meals.error));
    return card;
  }
  if (!meals.meals.length) card.append(el("p", { class: "muted" }, "Composez un repas dans « Estimer », puis « Enregistrer comme repas »."));
  card.append(el("div", { class: "results" }, meals.meals.map((meal) => el("button", {
    type: "button",
    class: "result",
    onclick: () => editMeal(meal, refresh),
  },
    el("span", {}, el("strong", {}, meal.name),
      meal.default_for_slot ? el("span", { class: "muted" }, ` · ${slotLabel(meal.default_for_slot)}`) : "",
      el("br"), el("span", { class: "muted" }, meal.items.map((i) => `${i.name} ${i.grams} g`).join(", ")),
    ),
    el("span", { class: "muted num" }, macroLine(meal.totals)),
  ))));
  return card;
}

function editMeal(meal, refresh) {
  openForm({
    title: meal.name,
    fields: [
      ...meal.items.map((item, index) => field(`${item.name} (g)`, numberInput(`g${index}`, { value: item.grams, min: 0.1, max: 5000, required: true }))),
      field("Repas par défaut", slotSelect("edit-meal-slot", meal.default_for_slot ?? "dinner")),
    ],
    danger: {
      label: "Supprimer",
      onClick: async () => {
        if (!confirm(`Supprimer le repas « ${meal.name} » ? Les jours déjà logués ne changent pas.`)) return { ok: true };
        const result = await api("delete_meal", { meal: meal.id });
        if (result.ok) {
          toast(`${meal.name} supprimé`);
          refresh();
        }
        return result;
      },
    },
    onSubmit: async (data) => {
      const items = meal.items.map((item, index) => ({ ingredient: item.ingredient_id, grams: numberOf(data, `g${index}`) }));
      const result = await api("save_meal", { name: meal.name, items, default_for_slot: data.get("slot") });
      if (result.ok) {
        toast("Repas mis à jour");
        refresh();
      }
      return result;
    },
  });
}
