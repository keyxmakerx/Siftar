/* Settings > AI access: which AI apps may use Siftar over MCP, what each may
 * do, what waits for an answer, and the tags hidden from all of them.
 *
 * Text an AI app wrote (its reason for a request) is shown in quotes, as
 * plain text, and always says who wrote it. A new key is shown once. app.js
 * calls the function below with its helpers; nothing here runs by itself. */
"use strict";

(window.siftarPages = window.siftarPages || []).push((app) => {
  const { h, btn, pill, card, num, when, api, act, confirmDialog, passwordDialog, checkLine, SETTINGS_SECTIONS } = app;

  const PERMS = {
    see_tags: ["See tag names", "The names of Siftar's tags. Your own Immich tags are never listed."],
    see_counts: ["See how many items each tag has", "Numbers only, never which items. Needs tag names too."],
    see_albums: ["See album names", "The names of the albums Siftar made."],
  };
  const SETTINGS = [["allowed", "Allowed"], ["ask", "Ask me"], ["denied", "Denied"]];
  const RANK = { denied: 0, ask: 1, allowed: 2 };
  const TOOLS = {
    siftar_access: "Checked what it may do",
    list_tags: "Asked for tag names",
    count_tags: "Asked for counts",
    list_albums: "Asked for album names",
    request_permission: "Asked for a permission",
  };
  const permName = (p) => (PERMS[p] ? PERMS[p][0] : p);

  let root = null;
  let flash = null; // [key, line]: what the last action did, next to its card

  const note = (key) => (flash && flash[0] === key ? flash[1] : null);
  const slotFor = (key) => h("div", { role: "status" }, note(key));

  function paint(v, key, line) {
    flash = key ? [key, line] : null;
    if (root) root.replaceChildren(...parts(v));
  }

  // Ask for the password, then do it. Cancelling does nothing.
  async function withPassword(opts, fn) {
    const got = await passwordDialog(opts);
    if (got) await fn(got.password);
  }

  function picker(id, value, onchange) {
    return h("select.in", { id, onchange: (e) => onchange(e.target.value, e.target) },
      ...SETTINGS.map(([k, label]) => h("option", { value: k, selected: k === value }, label)));
  }

  // --------------------------------------------------------------- the switch

  function switchCard(v) {
    const slot = slotFor("switch");
    const b = v.enabled
      ? btn("Turn off", { kind: "g", onclick: () => act(b, slot, async () => paint(await api("ai", { on: false }), "switch", checkLine("ok", "AI access is off.", "No AI app can reach Siftar. Your connections are kept."))) })
      : btn("Turn on", { onclick: () => act(b, slot, () => withPassword({
        title: "Turn on AI access?",
        body: "AI apps you connect can then ask Siftar for what you allow. Nothing is allowed until you add a connection.",
        ok: "Turn on",
      }, async (password) => paint(await api("ai", { on: true, password }), "switch", checkLine("ok", "AI access is on.", "Add a connection for each AI app.")))) });
    return h("section.card",
      h("h2", "AI access ", v.enabled ? pill("On", "ok") : pill("Off")),
      h("p.say", "Lets an AI app you choose work with Siftar's tags and albums, through a standard called MCP."),
      checkLine("warn", "What an AI app reads leaves this server", "Tag and album names you let it see go to the company that runs the app. Hide any you want kept private."),
      checkLine("ok", "Never shared", "Pictures, file names, places, people, descriptions and text in pictures. There is no setting for them."),
      h("div.head", b), slot);
  }

  // ---------------------------------------------------------------- requests

  function requestsCard(v) {
    if (!v.requests.length) return null;
    const slot = slotFor("requests");
    const send = (b, r, answer, line) => act(b, slot, async () => {
      const go = async (password) => paint(await api(`ai/requests/${r.id}`, { answer, password }), "requests", checkLine("ok", line));
      if (answer !== "always") return go();
      return withPassword({
        title: `Always allow "${permName(r.permission)}"?`,
        body: `${r.connection} can then do this without asking. You can change it back at any time.`,
        ok: "Always allow",
      }, go);
    });
    return h("section.card", h("h2", "Waiting for your answer ", pill(num(v.requests.length), "warn")),
      ...v.requests.map((r) => {
        const once = r.kind === "use" ? btn("Allow for an hour", { onclick: () => send(once, r, "once", "Allowed for an hour.") }) : null;
        const always = btn("Always allow", { kind: once ? "g" : undefined, onclick: () => send(always, r, "always", "Allowed from now on.") });
        const deny = btn("Deny", { kind: "x", onclick: () => send(deny, r, "deny", "Denied. It can't ask the same again for a day.") });
        return h("div.wait.airq", h("span.dot.warn"),
          h("div.t", h("b", permName(r.permission)),
            h("span", `${r.connection} asks ${r.kind === "use" ? "to do this" : "to always be allowed to do this"}, ${when(r.at)}.`),
            r.reason ? h("span.meta", "Reason, written by the AI: ", h("q", r.reason)) : null),
          h("div.acts", once, always, deny));
      }), slot);
  }

  // ------------------------------------------------------------- connections

  function connectionCard(v, c) {
    const key = `conn-${c.id}`;
    const slot = slotFor(key);
    const change = (p, to, el) => act(el, slot, async () => {
      const from = c.permissions[p];
      const save = async (password) => paint(await api(`ai/connections/${c.id}/permissions`, { permissions: { [p]: to }, password }), key, checkLine("ok", "Saved.", "It works from the app's next question on."));
      el.value = from; // until it is saved
      if (RANK[to] <= RANK[from]) return save();
      return withPassword({ title: "Give this app more access?", body: `${c.name}: "${permName(p)}" becomes "${SETTINGS.find((s) => s[0] === to)[1]}".`, ok: "Save" }, save);
    });
    const off = btn("Disconnect", { kind: "x", onclick: () => act(off, slot, async () => {
      const yes = await confirmDialog({ title: `Disconnect ${c.name}?`, body: "Its key stops working at once. To use the app again, add a new connection.", ok: "Disconnect", danger: true });
      if (yes) paint(await api(`ai/connections/${c.id}/disconnect`, {}), "new", checkLine("ok", "Disconnected."));
    }) });
    return h("section.card", h("div.head", h("h2", c.name), h("div.end", off)),
      h("p.note", `Server: ${c.instance}. ${c.last_used ? `Last used ${when(c.last_used)}.` : "Not used yet."}`),
      h("div.perms", ...v.permissions.map((p) => {
        const id = `p-${c.id}-${p}`;
        return h("div.perm", h("label", { for: id }, h("b", permName(p)), h("span.note", PERMS[p] ? PERMS[p][1] : "")),
          picker(id, c.permissions[p], (to, el) => change(p, to, el)));
      })), slot);
  }

  function keyDialog(name, key, v) {
    return new Promise((resolve) => {
      const url = `${v.public_url || location.origin}/mcp`;
      const d = h("dialog.wide", { "aria-labelledby": "ai-k" });
      const said = h("p.note", { role: "status" });
      const copy = (what, text) => btn(`Copy ${what}`, { kind: "g", onclick: async () => {
        try { await navigator.clipboard.writeText(text); said.textContent = "Copied."; }
        catch { said.textContent = "Couldn't copy. Select it and copy it by hand."; }
      } });
      d.append(h("h2", { id: "ai-k" }, `Connect ${name}`),
        h("p.say", "In the AI app, add an MCP server with this address and key. Use the key as a \"Bearer\" token in the Authorization header."),
        h("p.note", "Address"), h("p.key", url),
        h("p.note", "Key"), h("p.key", key),
        h("div.head", copy("address", url), copy("key", key)), said,
        h("p.note.warn", "The key is shown only this once. Anyone who has it can do what you allow here. If you lose it, disconnect and add the app again."),
        h("div.end", btn("I've saved the key", { onclick: () => { d.close(); d.remove(); resolve(); } })));
      // Escape doesn't close it: the key must not vanish by accident.
      d.addEventListener("cancel", (e) => e.preventDefault());
      document.body.appendChild(d);
      d.showModal();
    });
  }

  function newCard(v) {
    const slot = slotFor("new");
    if (!v.enabled) return v.connections.length ? null : slot;
    if (!v.servers.length) return card("Connect an AI app", h("p.note", "Add an Immich server first, in Settings > Immich servers."), slot);
    const name = h("input.in", { id: "ai-name", type: "text", maxlength: "60", required: true, autocomplete: "off", placeholder: "For example: Claude on my laptop" });
    const server = h("select.in", { id: "ai-server" }, ...v.servers.map((s) => h("option", { value: s }, s)));
    const chosen = Object.fromEntries(v.permissions.map((p) => [p, "ask"]));
    const b = h("button.btn", { type: "submit" }, "Add connection");
    const form = h("form.ed", { onsubmit: (e) => {
      e.preventDefault();
      act(b, slot, () => withPassword({ title: `Connect ${name.value.trim()}?`, body: "You get a key to put in the AI app.", ok: "Add connection" }, async (password) => {
        const r = await api("ai/connections", { name: name.value, instance: server.value, permissions: chosen, password });
        await keyDialog(name.value.trim(), r.key, r);
        r.key = "";
        paint(r, "new", checkLine("ok", "Connection added."));
      }));
    } },
    h("div.g2", h("label.f", { for: "ai-name" }, "Name, for you to tell apps apart", name), h("label.f", { for: "ai-server" }, "Server it may see", server)),
    h("div.perms", ...v.permissions.map((p) => {
      const id = `new-${p}`;
      return h("div.perm", h("label", { for: id }, h("b", permName(p)), h("span.note", PERMS[p] ? PERMS[p][1] : "")),
        picker(id, "ask", (to) => { chosen[p] = to; }));
    })),
    h("p.note", "Allowed: it can, without asking. Ask me: each time waits here for your answer. Denied: it can't, and can't ask."),
    h("div.head", b), slot);
    return card("Connect an AI app", form);
  }

  // ------------------------------------------------------------- hidden tags

  function hiddenCard(v) {
    const slot = slotFor("hidden");
    const tag = h("input.in", { id: "ai-tag", type: "text", maxlength: "300", required: true, autocomplete: "off", spellcheck: "false" });
    const scope = h("select.in", { id: "ai-scope" }, h("option", { value: "items" }, "The tag and every item that has it"), h("option", { value: "name" }, "Only the tag's name"));
    const b = h("button.btn", { type: "submit" }, "Hide");
    const save = async (body, line) => paint(await api("ai/hidden", body), "hidden", checkLine("ok", line, "It holds for every AI app, from now on."));
    const form = h("form.ed", { onsubmit: (e) => {
      e.preventDefault();
      act(b, slot, () => save({ tag: tag.value, scope: scope.value }, "Hidden."));
    } },
    h("div.g2", h("label.f", { for: "ai-tag" }, "Tag, written as in Immich", tag), h("label.f", { for: "ai-scope" }, "Hide", scope)),
    h("div.head", b));
    const rows = v.hidden.map((x) => {
      const show = btn("Stop hiding", { kind: "g", onclick: () => act(show, slot, () => withPassword({
        title: `Stop hiding ${x.tag}?`, body: "AI apps that may see tag names can then see it.", ok: "Stop hiding",
      }, async (password) => paint(await api(`ai/hidden/${x.id}/show`, { password }), "hidden", checkLine("ok", "No longer hidden.")))) });
      return h("tr", h("td", h("b", x.tag), x.matched === 0 ? h("div.note.warn", "No Immich tag had this name at the last count. Check the spelling.") : null),
        h("td", x.scope === "items" ? "Tag and its items" : "Name only"), h("td.r", show));
    });
    const out = h("div", { role: "status" });
    const look = btn("Show what AI apps can see", { kind: "g", onclick: () => act(look, out, async () => {
      const many = v.servers.length > 1;
      const all = await Promise.all(v.servers.map(async (s) => [s, await api(`ai/preview?instance=${encodeURIComponent(s)}`)]));
      out.replaceChildren(...all.flatMap(([s, p]) => [
        many ? h("h3", s) : null,
        h("p.note", `${num(p.tags.length)} tag names`), h("div.tags", ...p.tags.map((t) => h("span.tag", t))),
        h("p.note", `${num(p.albums.length)} album names`), h("div.tags", ...p.albums.map((t) => h("span.tag", t))),
      ].filter(Boolean)));
    }) });
    return h("section.card", h("h2", "Tags hidden from every AI app"),
      h("p.say", "A hidden tag is never named to an AI app, and neither are the tags below it. Your own Immich tags can be hidden too, so that items with them are left out of counts. An album that a rule fills using a hidden tag is left out as well."),
      rows.length ? h("div.scroll", h("table", h("thead", h("tr", h("th", "Tag"), h("th", "Hidden"), h("th.r", ""))), h("tbody", ...rows))) : h("p.note", "Nothing is hidden yet."),
      form, slot, h("div.head", look), out);
  }

  // ----------------------------------------------------------------- the log

  function logCard(v) {
    if (!v.log.length) return null;
    const how = { ok: pillOf("Answered", "ok"), asked: pillOf("Waited for you", "warn"), denied: pillOf("Refused", "err"), not_ready: pillOf("Was counting") };
    return card("What AI apps did", h("div.scroll", h("table",
      h("thead", h("tr", h("th", "When"), h("th", "App"), h("th", "What"), h("th", "Result"))),
      h("tbody", ...v.log.map((x) => h("tr", h("td", when(x.at)), h("td", x.connection), h("td", TOOLS[x.tool] || "Something else"),
        h("td", (how[x.outcome] || pillOf("Unknown"))(), x.n ? h("span.note", ` ${num(x.n)} names`) : null)))))));
  }
  const pillOf = (text, kind) => () => pill(text, kind);

  const parts = (v) => [switchCard(v), requestsCard(v), ...v.connections.map((c) => connectionCard(v, c)), newCard(v), hiddenCard(v), logCard(v)].filter(Boolean);

  async function section() {
    root = h("div.sec");
    paint(await api("ai"));
    return [root];
  }

  SETTINGS_SECTIONS.splice(2, 0, ["ai", "AI access", section]);
});
