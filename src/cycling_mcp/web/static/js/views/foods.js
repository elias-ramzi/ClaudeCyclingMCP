// Aliments: the food base and the saved meals, edited in place.
import {
  api, el, field, foodName, icon, kcal, num0, num1, numberInput, numberOf, openForm, problem, slotLabel, slotSelect, toast,
} from "../ui.js";

/** What a food needs to be logged, and what most foods never use. */
const REQUIRED = [
  ["kcal_100g", "Calories", { max: 900, required: true }],
  ["protein_100g", "Protéines (g)", { max: 100, required: true }],
  ["fiber_100g", "Fibres (g)", { max: 100, required: true }],
];
const OPTIONAL = [
  ["carbs_100g", "Glucides (g/100 g)", { max: 100 }],
  ["fat_100g", "Lipides (g/100 g)", { max: 100 }],
  ["package_price", "Prix du paquet (€)", { max: 1000 }],
  ["package_weight_g", "Poids du paquet (g)", { max: 100000 }],
];
const PORTION = ["default_portion_g", "Poids d'une portion (g)", { max: 5000 }];
const NUMBER_FIELDS = [...REQUIRED, PORTION, ...OPTIONAL];

let filterTimer;

export async function renderFoods(root, { refresh }) {
  const [foods, meals] = await Promise.all([api("search_ingredients", { limit: 1000 }), api("list_meals")]);
  if (!foods.ok) {
    root.replaceChildren(el("p", { class: "note warn" }, foods.error));
    return;
  }
  document.querySelector("[data-new-food]").onclick = () => editFood(null, refresh);
  // A redraw after an edit keeps the filter the food was found with.
  const previous = root.querySelector("input[type=search]")?.value ?? "";
  const filter = el("input", { type: "search", placeholder: `Chercher parmi ${foods.stored} aliments`, "aria-label": "Chercher un aliment", value: previous });
  const list = el("ul", { class: "entries", role: "list" });
  const draw = async () => {
    const text = filter.value.trim();
    const rows = text ? (await api("search_ingredients", { query: text, limit: 200 })).matches ?? [] : foods.matches;
    if (text !== filter.value.trim()) return;
    list.replaceChildren(...rows.map((food) => el("li", {}, el("button", { type: "button", class: "entry", onclick: () => editFood(food, refresh) },
      el("span", {}, foodName(food),
        el("span", { class: "muted num" }, `${num1(food.protein_100g)} g prot. · ${num1(food.fiber_100g)} g fibres`)),
      el("span", { class: "num" }, num0(food.kcal_100g)),
    ))));
    if (!rows.length) list.append(el("li", { class: "muted" }, text ? `Aucun aliment pour « ${text} ».` : "Ajoutez votre premier aliment."));
  };
  filter.addEventListener("input", () => {
    clearTimeout(filterTimer);
    filterTimer = setTimeout(draw, 180);
  });
  await draw();

  root.className = "columns";
  root.replaceChildren(
    mealsCard(meals, refresh),
    el("section", { class: "card main-column", "aria-label": "Aliments" },
      el("div", { class: "search" }, icon("search"), filter),
      el("p", { class: "list-head muted" }, el("span", {}, "Pour 100 g"), el("span", {}, "kcal")),
      list,
    ),
  );
}

/**
 * Create or correct a food. `onSaved` gets the stored row: the views redraw with
 * it, and the add panel puts a food just created straight on the plate.
 */
export function editFood(food, onSaved, { isNew = !food?.id } = {}) {
  const values = food ?? {};
  const number = ([key, label, opts]) =>
    field(label, numberInput(key, { value: values[key], ...opts }), opts.required ? { error: "Obligatoire." } : {});
  const state = el("select", { name: "state" },
    [["as_sold", "Tel quel"], ["cooked", "Cuit"], ["raw", "Cru"]].map(([v, l]) => el("option", { value: v, selected: (values.state ?? "as_sold") === v }, l)),
  );
  const fields = [
    field("Nom", el("input", { name: "name", required: true, value: values.name ?? "", autofocus: true }), { error: "Donnez un nom à l'aliment." }),
    el("fieldset", {}, el("legend", {}, "Pour 100 g"), el("div", { class: "grid-3" }, REQUIRED.map(number))),
    el("div", { class: "grid-2" },
      number(PORTION),
      field("Nom de la portion", el("input", { name: "portion_label", value: values.portion_label ?? "", placeholder: "1 pot" })),
    ),
    field("Pesé", state),
    values.note || !isNew ? field("Note", el("textarea", { name: "note", rows: 2 }, values.note ?? "")) : "",
    el("details", {},
      el("summary", {}, "Plus d'options"),
      el("div", { class: "stack" },
        field("Autres noms", el("input", { name: "aliases", value: (values.aliases ?? []).join(", ") }), { hint: "Séparés par des virgules." }),
        el("div", { class: "grid-2" }, OPTIONAL.map(number)),
        el("label", { class: "check" },
          el("input", { type: "checkbox", name: "counts_toward_protein", checked: values.counts_toward_protein ?? true }),
          el("span", {}, "Compter ses protéines", el("span", { class: "hint" }, "À décocher pour le collagène.")),
        ),
      ),
    ),
  ];
  const collect = (data) => {
    const item = { name: String(data.get("name")).trim(), state: data.get("state"), counts_toward_protein: data.get("counts_toward_protein") === "on" };
    const aliasList = String(data.get("aliases") ?? "").split(",").map((a) => a.trim()).filter(Boolean);
    if (aliasList.length) item.aliases = aliasList;
    const label = String(data.get("portion_label") ?? "").trim();
    if (label) item.portion_label = label;
    const note = String(data.get("note") ?? "").trim();
    if (note) item.note = note;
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
      confirm: "Supprimer de la base",
      onClick: async () => {
        const result = await api("delete_ingredient", { ingredient_id: values.id });
        if (result.ok) {
          toast(`${values.name} supprimé`);
          onSaved();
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
        if (!changes.note && values.note) clear.push("note");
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
      onSaved(item);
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
  if (!meals.meals.length) {
    card.append(el("p", { class: "muted" }, "Quand vous ajoutez plusieurs aliments ensemble, « Garder comme repas » les retrouve ici."));
    return card;
  }
  card.append(el("ul", { class: "entries", role: "list" }, meals.meals.map((meal) => el("li", {}, el("button", {
    type: "button",
    class: "entry",
    onclick: () => editMeal(meal, refresh),
  },
    el("span", {}, meal.name, el("span", { class: "muted" },
      [meal.default_for_slot ? slotLabel(meal.default_for_slot) : null, `${meal.items.length} aliments`].filter(Boolean).join(" · "))),
    el("span", { class: "num" }, kcal(meal.totals.kcal)),
  )))));
  return card;
}

function editMeal(meal, refresh) {
  openForm({
    title: meal.name,
    fields: [
      ...meal.items.map((item, index) => field(`${item.name} (g)`, numberInput(`g${index}`, { value: item.grams, min: 0.1, max: 5000, required: true }))),
      field("Proposé au", slotSelect("edit-meal-slot", meal.default_for_slot ?? "dinner")),
    ],
    danger: {
      label: "Supprimer",
      confirm: "Supprimer ce repas",
      onClick: async () => {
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
