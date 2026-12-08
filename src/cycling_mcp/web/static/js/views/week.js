// Semaine: the week is where the deficit is judged, never a single day.
import { addDays, api, el, kcal, mondayOf, num0, num1, shortDay, DAY_TYPES } from "../ui.js";

export async function renderWeek(root, { state, setDate }) {
  const start = mondayOf(state.date);
  const end = addDays(start, 6);
  const [week, goal] = await Promise.all([api("week_summary", { start, end }), api("get_goal")]);
  if (!week.ok) {
    root.replaceChildren(el("p", { class: "note warn" }, week.error));
    return;
  }
  const nav = el("div", { class: "row" },
    el("button", { type: "button", onclick: () => setDate(addDays(start, -7)) }, "‹ Semaine précédente"),
    el("button", { type: "button", onclick: () => setDate(addDays(start, 7)) }, "Semaine suivante ›"),
  );
  root.replaceChildren(nav, averagesCard(week), daysCard(week, setDate), weightCard(week, goal));
}

function averagesCard(week) {
  const a = week.averages ?? {};
  const line = (label, value, target, diff, unit) =>
    el("li", {}, el("strong", {}, label), " ", el("span", { class: "num" },
      `${num0(value)} ${unit}/jour`,
      target != null ? ` · objectif ${num0(target)} (${diff > 0 ? "+" : ""}${num0(diff)})` : "",
    ));
  return el("section", { class: "card", "aria-labelledby": "week-avg-h" },
    el("header", {},
      el("h2", { id: "week-avg-h" }, "Moyennes"),
      el("span", { class: "muted" }, `${a.logged_days ?? 0} jour(s) logué(s) sur ${a.days_in_range ?? 7}`),
    ),
    a.logged_days
      ? el("ul", { role: "list", class: "stack" },
          line("Calories", a.kcal_per_day, a.target_kcal_per_day, a.kcal_vs_target_per_day, "kcal"),
          line("Protéines", a.protein_g_per_day, a.target_protein_g_per_day, a.protein_g_vs_target_per_day, "g"),
          line("Fibres", a.fiber_g_per_day, a.target_fiber_g_per_day, a.fiber_g_vs_target_per_day, "g"),
        )
      : el("p", { class: "muted" }, "Rien de logué cette semaine."),
    week.unlogged_note ? el("p", { class: "note" }, "Les jours sans rien de logué sont exclus des moyennes, pas comptés à zéro.") : "",
    week.cost?.total ? el("p", { class: "muted num" }, `Coût : ${num1(week.cost.total)} €`) : "",
  );
}

function daysCard(week, setDate) {
  const max = Math.max(1, ...week.days.map((d) => Math.max(d.totals?.kcal ?? 0, d.targets?.kcal ?? 0)));
  return el("section", { class: "card", "aria-labelledby": "week-days-h" },
    el("h2", { id: "week-days-h" }, "Jour par jour"),
    el("div", { class: "week-days" }, week.days.map((day) => {
      const eaten = day.totals?.kcal;
      const target = day.targets?.kcal;
      return el("button", {
        type: "button",
        class: `week-day result${day.logged ? "" : " unlogged"}`,
        onclick: () => { setDate(day.date); location.hash = "#/aujourdhui"; },
        "aria-label": `${shortDay(day.date)} : ${day.logged ? kcal(eaten) : "rien de logué"}${target ? `, objectif ${kcal(target)}` : ""}`,
      },
        el("span", {}, shortDay(day.date), el("br"), el("span", { class: "muted" }, DAY_TYPES[day.day_type] ?? day.day_type ?? "")),
        el("span", { class: "bar", "aria-hidden": "true" }, el("span", { style: { "--w": `${Math.round(((eaten ?? 0) / max) * 100)}%` } })),
        el("span", { class: "num" }, day.logged ? num0(eaten) : "—", target ? el("span", { class: "muted" }, ` / ${num0(target)}`) : ""),
      );
    })),
  );
}

function weightCard(week, goal) {
  const trend = week.weight_trend ?? {};
  const children = [el("h2", { id: "week-weight-h" }, "Poids")];
  if (goal.ok && goal.current_weight) {
    children.push(el("p", { class: "num" }, `Dernière pesée : ${num1(goal.current_weight.value_kg)} kg (${goal.current_weight.effective_date})`));
  }
  if (trend.trend) {
    const t = trend.trend;
    children.push(el("p", { class: "num" }, Object.entries(t)
      .filter(([, v]) => typeof v === "number")
      .map(([k, v]) => `${k.replaceAll("_", " ")} : ${num1(v)}`)
      .join(" · ")));
  }
  if (trend.note) children.push(el("p", { class: "note" }, trend.note));
  const active = goal.ok ? goal.active : null;
  if (active) {
    children.push(el("p", {},
      el("strong", {}, "Objectif : "),
      `${active.goal_type}${active.target_weight_kg ? ` → ${num1(active.target_weight_kg)} kg` : ""}`,
      active.rate_kg_per_week ? ` à ${num1(active.rate_kg_per_week)} kg/semaine` : "",
    ));
  }
  children.push(el("button", { type: "button", command: "show-modal", commandfor: "weight-dialog" }, "Nouvelle pesée"));
  return el("section", { class: "card", "aria-labelledby": "week-weight-h" }, children);
}
