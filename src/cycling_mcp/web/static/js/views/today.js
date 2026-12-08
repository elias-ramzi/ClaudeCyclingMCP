// Aujourd'hui: where the day stands, what is left, and every entry.
import {
  api, el, field, grams, kcal, macroLine, num0, num1, numberInput, numberOf, openForm,
  slotLabel, slotSelect, SLOTS, toast, DAY_TYPES, problem,
} from "../ui.js";

export async function renderToday(root, { state, refresh }) {
  const day = await api("day_summary", { date_str: state.date });
  if (!day.ok) {
    root.replaceChildren(el("p", { class: "note warn" }, day.error));
    return;
  }
  const blocks = [];
  blocks.push(day.targets ? meters(day) : targetsMissing(day, state, refresh));
  for (const key of ["estimates_note", "unknown_macros_note", "protein_note"]) {
    if (day[key]) blocks.push(el("p", { class: "note" }, day[key]));
  }
  blocks.push(...SLOTS.map(([slot]) => slotBlock(day, slot, refresh)));
  root.replaceChildren(...blocks);
}

function meters(day) {
  const items = [
    ["kcal", "Calories", "kcal"],
    ["protein_g", "Protéines", "g"],
    ["fiber_g", "Fibres", "g"],
  ];
  const typeLabel = DAY_TYPES[day.day_type] ?? day.day_type;
  return el(
    "section",
    { class: "card", "aria-label": "Ce qu'il reste" },
    el("header", {},
      el("h2", {}, "Il reste"),
      el("span", { class: "chip" }, typeLabel, day.target_source === "overridden" ? " · ajusté" : ""),
    ),
    el("div", { class: "meters" },
      items.map(([key, label, unit]) => {
        const target = day.targets[key];
        const eaten = day.totals[key] ?? 0;
        const left = day.remaining[key];
        return el("div", { class: `meter${left < 0 ? " over" : ""}`, dataset: { macro: key } },
          el("span", { class: "muted" }, label),
          el("span", { class: "left num" }, num0(left), " ", el("small", {}, unit)),
          el("meter", { min: 0, max: target, value: Math.min(eaten, target), "aria-label": `${label} mangées` }),
          el("span", { class: "of num" }, `${num0(eaten)} / ${num0(target)}`),
        );
      }),
    ),
  );
}

function targetsMissing(day, state, refresh) {
  const card = el("section", { class: "card" },
    el("h2", {}, "Pas encore d'objectifs pour ce jour"),
    el("p", { class: "muted" },
      `Mangé : ${macroLine(day.totals)}. Les objectifs se calculent à partir du métabolisme, `,
      "de l'entraînement du jour et de l'objectif de poids.",
    ),
  );
  const button = el("button", { type: "button", class: "primary" }, "Calculer les objectifs");
  button.addEventListener("click", async () => {
    button.disabled = true;
    const suggestion = await api("suggest_targets", { date_str: state.date });
    button.disabled = false;
    if (!suggestion.ok) {
      card.append(el("p", { class: "note warn" }, suggestion.error));
      return;
    }
    const proposed = suggestion.days[0];
    const s = proposed.suggested;
    const working = el("details", {},
      el("summary", {}, "Le calcul"),
      el("ol", {}, proposed.steps.map((step) => el("li", {}, step))),
    );
    openForm({
      title: "Objectifs du jour",
      submitLabel: "Valider",
      fields: [
        el("p", { class: "muted" }, `Proposé : ${kcal(s.kcal)}, ${grams(s.protein_g)} de protéines, ${grams(s.fiber_g)} de fibres.`),
        working,
        field("Calories (kcal)", numberInput("kcal", { value: s.kcal, min: 500, max: 12000, step: 1, required: true }),
          { hint: "Modifiez seulement pour ajuster", error: "entre 500 et 12 000 kcal." }),
        field("Protéines (g)", numberInput("protein_g", { value: s.protein_g, max: 500, required: true })),
        field("Fibres (g)", numberInput("fiber_g", { value: s.fiber_g, max: 200, required: true })),
      ],
      onSubmit: async (data) => {
        const values = { kcal: numberOf(data, "kcal"), protein_g: numberOf(data, "protein_g"), fiber_g: numberOf(data, "fiber_g") };
        const changed = values.kcal !== s.kcal || values.protein_g !== s.protein_g || values.fiber_g !== s.fiber_g;
        // Unchanged means "as suggested": filing the numbers back would mark them overridden.
        const result = await api("confirm_targets", changed ? { date_str: state.date, ...values } : { date_str: state.date });
        if (problem(result)) return { ok: false, error: problem(result) };
        if (result.ok) {
          toast("Objectifs enregistrés");
          refresh();
        }
        return result;
      },
    });
  });
  card.append(button);
  return card;
}

function slotBlock(day, slot, refresh) {
  const data = day.slots.find((s) => s.slot === slot);
  const rows = [];
  if (data) {
    for (const meal of data.meals ?? []) {
      rows.push(el("div", { class: "meal-group" }, `${meal.meal_name} — ${kcal(meal.totals.kcal)}`));
      rows.push(...meal.entries.map((entry) => entryRow(entry, refresh)));
    }
    rows.push(...(data.entries ?? []).map((entry) => entryRow(entry, refresh)));
  }
  if (!rows.length) rows.push(el("div", { class: "empty" }, "Rien pour l'instant."));
  return el("section", { class: "slot", "aria-label": slotLabel(slot) },
    el("h2", {}, el("span", {}, slotLabel(slot)), data ? el("span", { class: "num muted" }, kcal(data.totals.kcal)) : ""),
    el("div", { class: "entries" }, rows),
  );
}

function entryRow(entry, refresh) {
  const details = [];
  if (entry.grams != null) details.push(grams(entry.grams));
  details.push(macroLine(entry));
  return el("div", { class: "entry" },
    el("div", { class: "what" },
      el("strong", {}, entry.label, entry.is_estimate ? " " : "", entry.is_estimate ? el("span", { class: "chip estimate" }, "≈ estimation") : ""),
      el("span", { class: "macros num" }, details.join(" · ")),
      entry.note ? el("span", { class: "muted" }, entry.note) : "",
    ),
    el("button", { type: "button", "aria-label": `Modifier ${entry.label}`, onclick: () => editEntry(entry, refresh) }, "Modifier"),
  );
}

function editEntry(entry, refresh) {
  const fields = [];
  if (!entry.is_estimate) {
    fields.push(field("Quantité (g)", numberInput("grams", { value: entry.grams, min: 0.1, max: 5000, required: true }),
      { error: "une quantité supérieure à zéro." }));
  }
  fields.push(field("Repas", slotSelect("edit-slot", entry.slot)));
  fields.push(field("Note", el("input", { name: "note", value: entry.note ?? "" })));
  openForm({
    title: entry.label,
    fields,
    danger: {
      label: "Supprimer",
      onClick: async () => {
        const result = await api("delete_log_entry", { entry_id: entry.id });
        if (result.ok) {
          toast(`${entry.label} supprimé`);
          refresh();
        }
        return result;
      },
    },
    onSubmit: async (data) => {
      const body = { entry_id: entry.id };
      const g = numberOf(data, "grams");
      if (g !== undefined && g !== entry.grams) body.grams = g;
      if (data.get("slot") !== entry.slot) body.slot = data.get("slot");
      const note = String(data.get("note") ?? "").trim();
      if (note !== (entry.note ?? "")) {
        if (note) body.note = note;
        else body.clear = ["note"];
      }
      if (Object.keys(body).length === 1) return { ok: true };
      const result = await api("edit_log_entry", body);
      if (result.ok) {
        toast("Modifié");
        refresh();
      }
      return result;
    },
  });
}

