// Health of the moving parts: Discord bot (start/stop), each agent's model, safety limits, and the live log.

import { api } from "../api.js";
import { attempt, every, h } from "../ui.js";

const ROLE_LABELS = { dj: "DJ", curator: "Curator", orchestrator: "Orchestrator" };

const BOT_LABELS = {
  online: "Online", connecting: "Connecting…", not_configured: "Not set up", error: "Error", stopped: "Stopped", off: "Off",
};

export default {
  id: "system",
  title: "System",
  icon: "settings",

  async mount(el) {
    const cards = h("div", { class: "grid" });
    let catalog = { models: [], status: "Checking the local Codex login…" };
    let saving = false;
    const log = h("pre", { class: "log" }, "Loading…");
    el.append(
      h("div", { class: "page-head" },
        h("div", {}, h("h1", {}, "System"), h("p", {}, "Everything running in this process.")),
        h("a", { class: "btn small", href: "/docs", target: "_blank" }, "API docs")),
      cards,
      h("div", { class: "card", style: { marginTop: "16px" } }, h("h2", {}, "Log"), log));

    async function loadStatus(force = false) {
      const s = await api("/status").catch(() => null);
      if (!s) return;
      if (saving || (!force && document.activeElement?.tagName === "SELECT" && cards.contains(document.activeElement))) return;
      const bot = s.bot;
      const running = bot.state === "online" || bot.state === "connecting";
      cards.replaceChildren(
        h("div", { class: "card" },
          h("h2", {}, "Discord bot"),
          h("div", { class: "bot-state" }, h("span", { class: `dot ${bot.state}` }), BOT_LABELS[bot.state] || bot.state),
          h("p", { class: "muted", style: { marginTop: 0 } }, bot.detail || (running ? "" : "Not running.")),
          running
            ? h("button", { class: "btn danger", onclick: () => botAction("stop") }, "Stop bot")
            : h("button", { class: "btn primary", onclick: () => botAction("start") }, "Start bot")),
        agentCard(s.agent, catalog, setModel),
        kvCard("Safety (enforced in code)", {
          "Max volume": s.safety.max_volume,
          "Volume cap now": s.safety.volume_cap_now,
          "Quiet hours": `${s.safety.quiet_hours} (${s.safety.quiet_mode})`,
          "In quiet hours": s.safety.in_quiet_hours ? "yes" : "no",
        }),
        kvCard("This process", {
          Started: new Date(s.started_at).toLocaleString(),
          Memory: s.memory.enabled ? s.memory.path : "off",
          "Playback watcher": s.watcher ? "running" : "stopped",
          "Log file": s.log_file || "none",
        }));
    }

    async function setModel(role, model) {
      saving = true;
      for (const select of cards.querySelectorAll("select")) select.disabled = true;
      try {
        await attempt(() => api(`/agents/${role}/model`, { method: "PUT", body: { model: model || null } }));
      } finally {
        saving = false;
        for (const select of cards.querySelectorAll("select")) select.disabled = false;
        await loadStatus(true);
      }
    }

    async function botAction(action) {
      await attempt(() => api(`/bot/${action}`, { method: "POST" }));
      loadStatus();
    }

    async function loadLog() {
      const { lines } = await api("/logs?lines=300").catch(() => ({ lines: null }));
      if (!lines) return;
      const atBottom = log.scrollTop + log.clientHeight >= log.scrollHeight - 20;
      log.textContent = lines.join("\n") || "(empty)";
      if (atBottom) log.scrollTop = log.scrollHeight;
    }

    const stopStatus = every(5000, loadStatus);
    const stopLog = every(5000, loadLog);
    api("/agents/codex/models").then(({ models, error }) => {
      catalog = { models, status: error || "Codex is signed in with ChatGPT." };
      loadStatus();
    }).catch((err) => { catalog = { models: [], status: err.message }; loadStatus(); });
    return () => { stopStatus(); stopLog(); };
  },
};

// Each agent's model as a dropdown; "Default" means the one in config.toml. Applies from the next request.
function modelLabel(model) {
  if (model === "codex") return "GPT · Codex default";
  if (model.startsWith("codex:")) return model.slice(6);
  return `Claude · ${model}`;
}

function agentCard(agent, catalog, setModel) {
  const pickers = Object.entries(agent.models).map(([role, m]) => {
    const gpt = [{ value: "codex", label: "Codex default" }, ...catalog.models];
    if (m.chosen && m.model.startsWith("codex:") && !gpt.some((c) => c.value === m.model)) {
      gpt.push({ value: m.model, label: modelLabel(m.model) });
    }
    const select = h("select", { class: "input", "aria-label": `${ROLE_LABELS[role] || role} model`,
                                 onchange: (e) => setModel(role, e.target.value) },
      h("option", { value: "" }, `Configured default (${modelLabel(m.default)})`),
      h("optgroup", { label: "Claude" }, agent.choices.map((c) => h("option", { value: c }, modelLabel(c)))),
      h("optgroup", { label: "GPT · ChatGPT subscription" }, gpt.map((c) => h("option", { value: c.value }, `GPT · ${c.label}`))));
    select.value = m.chosen ? m.model : "";
    return h("label", { class: "agent-picker" }, ROLE_LABELS[role] || role, select);
  });
  return h("div", { class: "card" }, h("h2", {}, "Agents"),
    pickers, h("dl", { class: "kv" }, h("dt", {}, "Music service"), h("dd", {}, agent.service)),
    h("p", { class: "muted" }, catalog.status),
    h("p", { class: "muted" }, "Changes apply on the next request. Switching providers or GPT models starts a fresh conversation with your saved taste and playlists."));
}

function kvCard(title, pairs) {
  return h("div", { class: "card" }, h("h2", {}, title),
    h("dl", { class: "kv" }, Object.entries(pairs).flatMap(([k, v]) => [h("dt", {}, k), h("dd", {}, String(v))])));
}
