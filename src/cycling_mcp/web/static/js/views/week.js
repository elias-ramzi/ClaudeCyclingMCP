// Semaine: the week is where the deficit is judged, never a single day.
import {
  DAY_TYPES, addDays, api, dateLabel, el, kcal, mondayOf, num0, num1, rangeLabel, shortDay, todayIso, weighButton,
} from "../ui.js";

export async function renderWeek(root, { state, setDate }) {
  const start = state.week;
  const end = addDays(start, 6);
  const [week, goal] = await Promise.all([api("week_summary", { start, end }), api("get_goal")]);
  if (start !== state.week) return; // stepped to another week while this one loaded
  const thisWeek = mondayOf(todayIso());
  document.getElementById("h-semaine").textContent =
    start === thisWeek ? "Cette semaine" : start === addDays(thisWeek, -7) ? "Semaine dernière" : `Semaine du ${dateLabel(start)}`;
  document.getElementById("week-sub").textContent = rangeLabel(start, end);
  if (!week.ok) {
    root.replaceChildren(el("p", { class: "note warn" }, week.error));
    return;
  }
  root.className = "columns";
  root.replaceChildren(
    averagesCard(week),
    el("div", { class: "main-column" }, daysCard(week, setDate)),
    weightCard(week, goal),
  );
}

function averagesCard(week) {
  const a = week.averages ?? {};
  const card = el("section", { class: "card", "aria-labelledby": "week-avg-h" }, el("h2", { id: "week-avg-h" }, "Moyenne par jour"));
  if (!a.logged_days) {
    card.append(el("p", { class: "muted" }, "Rien de noté cette semaine."));
    return card;
  }
  const stat = (label, key, unit) => {
    const target = a[`target_${key}_per_day`];
    return el("div", { class: "stat" },
      el("dt", {}, label),
      el("dd", { class: "num" }, el("strong", {}, `${num0(a[`${key}_per_day`])} ${unit}`),
        target != null ? el("span", { class: "muted" }, ` / ${num0(target)}`) : ""),
    );
  };
  card.append(
    el("dl", { class: "stats" }, stat("Calories", "kcal", "kcal"), stat("Protéines", "protein_g", "g"), stat("Fibres", "fiber_g", "g")),
    // A day with nothing noted is left out of the mean, never counted as zero.
    el("p", { class: "muted" }, `Sur ${a.logged_days === 1 ? "le seul jour noté" : `les ${a.logged_days} jours notés`}.`),
    week.cost?.total ? el("p", { class: "muted num" }, `Coût connu : ${num1(week.cost.total)} €`) : "",
  );
  return card;
}

function daysCard(week, setDate) {
  const today = todayIso();
  const max = Math.max(1, ...week.days.map((d) => Math.max(d.totals?.kcal ?? 0, d.targets?.kcal ?? 0)));
  const share = (value) => `${Math.round((value / max) * 1000) / 10}%`;
  const hasTargets = week.days.some((day) => day.targets);
  return el("section", { class: "card", "aria-labelledby": "week-days-h" },
    el("header", {},
      el("h2", { id: "week-days-h" }, "Calories"),
      hasTargets ? el("span", { class: "legend muted" }, el("span", { class: "tick", "aria-hidden": "true" }), "objectif") : "",
    ),
    el("ul", { class: "week-days", role: "list" }, week.days.map((day) => {
      const eaten = day.totals?.kcal;
      const target = day.targets?.kcal;
      const type = day.day_type && day.day_type !== "rest" ? DAY_TYPES[day.day_type] ?? day.day_type : "";
      const spoken = day.logged ? kcal(eaten) : "rien de noté";
      return el("li", {}, el("button", {
        type: "button",
        class: `week-day${day.date === today ? " today" : ""}`,
        onclick: () => { setDate(day.date); location.hash = "#/aujourdhui"; },
        "aria-label": `${shortDay(day.date)}${type ? `, ${type}` : ""} : ${spoken}${target ? `, objectif ${kcal(target)}` : ""}`,
      },
        el("span", {}, shortDay(day.date), type ? el("span", { class: "muted" }, type) : ""),
        el("span", { class: "bar", "aria-hidden": "true" },
          day.logged ? el("span", { class: "fill", style: { "--w": share(eaten) } }) : "",
          target ? el("span", { class: "tick", style: { "--at": share(target) } }) : "",
        ),
        el("span", { class: "num" }, day.logged ? num0(eaten) : ""),
      ));
    })),
  );
}

function weightCard(week, goal) {
  const weight = goal.ok ? goal.current_weight : null;
  const active = goal.ok ? goal.active : null;
  const perWeek = week.weight_trend?.kg_per_week;
  const aims = [];
  if (active?.milestone_weight_kg && goal.to_milestone_kg > 0) aims.push(`palier ${num1(active.milestone_weight_kg)} kg`);
  if (active?.target_weight_kg) aims.push(`objectif ${num1(active.target_weight_kg)} kg`);
  return el("section", { class: "card weigh", "aria-label": "Poids" },
    el("div", {},
      weight
        ? el("p", {}, el("strong", { class: "num" }, `${num1(weight.value_kg)} kg`), el("span", { class: "muted" }, ` le ${dateLabel(weight.effective_date)}`))
        : el("p", { class: "muted" }, "Pas encore de pesée"),
      aims.length ? el("p", { class: "muted num" }, aims.join(", ").replace(/^./, (c) => c.toUpperCase())) : "",
      perWeek != null ? el("p", { class: "muted num" }, `${perWeek > 0 ? "+" : perWeek < 0 ? "−" : ""}${num1(Math.abs(perWeek))} kg par semaine`) : "",
    ),
    weighButton(),
  );
}
