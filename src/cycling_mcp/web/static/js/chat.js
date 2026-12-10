// The coach chat: one conversation per day, streamed from /chat as server-sent events.
// Model output is rendered from a small markdown subset into text nodes only.
import { el, todayIso, onDialogOpen } from "./ui.js";

const TOOL_LABELS = {
  day_summary: "lit la journée",
  week_summary: "lit la semaine",
  estimate_meal: "estime le repas",
  search_ingredients: "cherche dans la base",
  list_meals: "lit les repas",
  get_profile: "lit le profil",
  get_goal: "lit l'objectif",
  suggest_targets: "calcule les objectifs",
  get_week: "lit l'entraînement",
  log_food: "note",
  log_meal: "note le repas",
  edit_log_entry: "corrige une entrée",
  delete_log_entry: "supprime une entrée",
  add_ingredients: "ajoute à la base",
  update_ingredient: "modifie un aliment",
  save_meal: "enregistre le repas",
  confirm_targets: "enregistre les objectifs",
  log_weight: "enregistre la pesée",
};

const STARTERS = ["Qu'est-ce que je peux manger ce soir ?", "Où en est ma journée ?", "Comment se passe ma semaine ?"];

const storeKey = (day) => `cuisine.chat.${day}`;

function load(day) {
  try {
    return JSON.parse(localStorage.getItem(storeKey(day))) ?? { sessionId: null, messages: [] };
  } catch {
    return { sessionId: null, messages: [] };
  }
}
function save(day, conversation) {
  try {
    localStorage.setItem(storeKey(day), JSON.stringify(conversation));
  } catch {
    /* the conversation still works; it just won't survive a reload */
  }
}

export function initChat({ state, refresh }) {
  const dialog = document.getElementById("coach-dialog");
  const log = document.getElementById("chat-log");
  const form = document.getElementById("chat-form");
  const input = document.getElementById("chat-input");
  const send = form.querySelector("button[type=submit]");
  const reset = document.querySelector("[data-chat-reset]");
  // The chat follows the calendar day, not the day shown: "what can I eat
  // tonight" is always about today.
  let day = todayIso();
  let conversation = load(day);

  const draw = () => {
    log.replaceChildren(...conversation.messages.map(renderMessage));
    reset.hidden = !conversation.messages.length;
    if (!conversation.messages.length) {
      log.append(
        el("p", { class: "muted" }, "Dites ce que vous avez mangé, le coach le note. Ou demandez-lui conseil :"),
        el("div", { class: "starters" }, STARTERS.map((text) =>
          el("button", { type: "button", onclick: () => { input.value = text; form.requestSubmit(); } }, text))),
      );
    }
    log.scrollTop = log.scrollHeight;
  };

  onDialogOpen(dialog, () => {
    if (day !== todayIso()) {
      day = todayIso();
      conversation = load(day);
    }
    draw();
    input.focus();
  });

  reset.addEventListener("click", () => {
    conversation = { sessionId: null, messages: [] };
    save(day, conversation);
    draw();
    input.focus();
  });

  document.addEventListener("cuisine:ask", (event) => {
    if (!dialog.open) dialog.showModal();
    input.value = event.detail;
    input.focus();
  });

  input.addEventListener("keydown", (event) => {
    if (event.key !== "Enter" || event.shiftKey) return;
    event.preventDefault();
    // An IME composing a word uses Enter to confirm it, not to send.
    if (event.isComposing || event.keyCode === 229) return;
    form.requestSubmit();
  });

  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const text = input.value.trim();
    if (!text || send.disabled) return;
    input.value = "";
    send.disabled = true;
    conversation.messages.push({ role: "user", text });
    const reply = { role: "assistant", text: "", tools: [] };
    conversation.messages.push(reply);
    draw();
    const bubble = log.lastElementChild;
    // Busy while streaming, so the live log is read once the answer is whole
    // rather than one fragment at a time.
    log.setAttribute("aria-busy", "true");

    let wrote = false;
    try {
      for await (const event of stream({ message: text, session_id: conversation.sessionId, today: day })) {
        if (event.type === "text") {
          reply.text += event.text;
          renderInto(bubble, reply);
        } else if (event.type === "tool") {
          reply.tools.push({ name: event.name, ok: null });
          renderInto(bubble, reply);
        } else if (event.type === "tool_result") {
          const pending = reply.tools.findLast((t) => t.name === event.name && t.ok === null);
          if (pending) pending.ok = event.ok;
          if (event.refresh) wrote = true;
          renderInto(bubble, reply);
        } else if (event.type === "done") {
          conversation.sessionId = event.session_id;
        } else if (event.type === "error") {
          reply.text += `\n\n⚠️ ${event.message}`;
          renderInto(bubble, reply);
        }
        log.scrollTop = log.scrollHeight;
      }
    } catch (error) {
      reply.text += `\n\n⚠️ ${error.message}`;
      renderInto(bubble, reply);
    } finally {
      log.setAttribute("aria-busy", "false");
      send.disabled = false;
      save(day, conversation);
      if (wrote) refresh();
    }
  });
}

/** POST /chat and yield each SSE `data:` payload as it arrives. */
async function* stream(body) {
  const response = await fetch("chat", {
    method: "POST",
    headers: { "content-type": "application/json", "x-cuisine": "1" },
    body: JSON.stringify(body),
  });
  if (!response.ok) {
    let message = `HTTP ${response.status}`;
    try {
      message = (await response.json()).error ?? message;
    } catch {
      /* keep the status */
    }
    throw new Error(message);
  }
  const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
  let buffer = "";
  for (;;) {
    const { value, done } = await reader.read();
    if (done) break;
    buffer += value;
    let cut;
    while ((cut = buffer.indexOf("\n\n")) !== -1) {
      const chunk = buffer.slice(0, cut);
      buffer = buffer.slice(cut + 2);
      const data = chunk.split("\n").filter((l) => l.startsWith("data: ")).map((l) => l.slice(6)).join("\n");
      if (data) yield JSON.parse(data);
    }
  }
}

function renderMessage(message) {
  const node = el("div", { class: `msg ${message.role}` });
  if (message.role === "user") node.textContent = message.text;
  else renderInto(node, message);
  return node;
}

function renderInto(node, message) {
  const parts = message.tools.map((tool) =>
    el("span", { class: `chip tool-chip${tool.ok === false ? " fail" : ""}` },
      tool.ok === null ? "… " : tool.ok ? "✓ " : "✕ ",
      TOOL_LABELS[tool.name] ?? tool.name,
    ),
  );
  node.replaceChildren(...parts, ...markdown(message.text));
}

// ---- a deliberately small markdown: paragraphs, lists, tables, **bold**, `code` ----

function inline(text) {
  const out = [];
  const pattern = /(\*\*[^*]+\*\*|`[^`]+`)/g;
  let last = 0;
  for (const match of text.matchAll(pattern)) {
    if (match.index > last) out.push(text.slice(last, match.index));
    const token = match[0];
    out.push(token.startsWith("**") ? el("strong", {}, token.slice(2, -2)) : el("code", {}, token.slice(1, -1)));
    last = match.index + token.length;
  }
  if (last < text.length) out.push(text.slice(last));
  return out;
}

export function markdown(source) {
  const blocks = [];
  const lines = source.replace(/\r/g, "").split("\n");
  let i = 0;
  while (i < lines.length) {
    const line = lines[i];
    if (!line.trim()) {
      i += 1;
      continue;
    }
    if (/^\s*\|.*\|\s*$/.test(line)) {
      const rows = [];
      while (i < lines.length && /^\s*\|.*\|\s*$/.test(lines[i])) rows.push(lines[i++]);
      const cells = (row) => row.trim().slice(1, -1).split("|").map((c) => c.trim());
      const body = rows.filter((row) => !/^\s*\|[\s:|-]+\|\s*$/.test(row)).map(cells);
      const [head, ...rest] = body;
      blocks.push(el("table", {},
        el("thead", {}, el("tr", {}, head.map((c) => el("th", { scope: "col" }, inline(c))))),
        el("tbody", {}, rest.map((r) => el("tr", {}, r.map((c) => el("td", {}, inline(c)))))),
      ));
      continue;
    }
    if (/^\s*([-*•]|\d+[.)])\s+/.test(line)) {
      const ordered = /^\s*\d/.test(line);
      const items = [];
      while (i < lines.length && /^\s*([-*•]|\d+[.)])\s+/.test(lines[i])) {
        items.push(el("li", {}, inline(lines[i].replace(/^\s*([-*•]|\d+[.)])\s+/, ""))));
        i += 1;
      }
      blocks.push(el(ordered ? "ol" : "ul", {}, items));
      continue;
    }
    const heading = line.match(/^#{1,4}\s+(.*)$/);
    if (heading) {
      blocks.push(el("p", {}, el("strong", {}, inline(heading[1]))));
      i += 1;
      continue;
    }
    const para = [];
    while (i < lines.length && lines[i].trim() && !/^\s*(\||[-*•]\s|\d+[.)]\s|#)/.test(lines[i])) para.push(lines[i++]);
    if (!para.length) para.push(lines[i++]);
    blocks.push(el("p", {}, para.flatMap((p, n) => (n ? [el("br"), ...inline(p)] : inline(p)))));
  }
  return blocks;
}
