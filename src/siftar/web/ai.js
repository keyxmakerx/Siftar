/* Settings > AI access: which AI apps may use Siftar over MCP, what each may
 * do, what waits for an answer, and the tags hidden from all of them.
 *
 * Text an AI app wrote (its reason for a request) is shown in quotes, as
 * plain text, and always says who wrote it. A new key is shown once. app.js
 * calls the function below with its helpers; nothing here runs by itself. */
"use strict";

(window.siftarPages = window.siftarPages || []).push((app) => {
  const { h, btn, pill, card, num, when, api, act, confirmDialog, passwordDialog, checkLine, SCREENS, SETTINGS_SECTIONS } = app;

  const PERMS = {
    see_tags: ["See tag names", "The names of Siftar's tags. Your own Immich tags aren't in it."],
    see_counts: ["See how many items each tag has", "Numbers only, never which items. Needs tag names too."],
    see_albums: ["See album names", "The names of the albums Siftar made."],
    tag_items: ["Put tags on items, or take them off", "By tag, for example everything with Beach. Only Siftar's tags, unless you open your own below. Needs tag names too."],
    merge_tags: ["Merge or rename tags", "On all your servers. Items change after you write the practice run. Needs tag names too."],
    album_items: ["Put items in albums, or take them out", "Only Siftar's albums, unless you open your own below. Items you put in Siftar's albums yourself stay. Needs tag and album names too."],
    edit_albums: ["Make and rename albums", "Only Siftar's albums, and none that your rules use, unless you open your own below. Needs album names too."],
    own_names: ["Use your own tags and albums", "The ones you made in Immich. It sees their names, and can use them in the changes above. Each such change waits for you. \"Set all\" never turns this one on."],
  };
  const SETTINGS = [["allowed", "Allowed"], ["ask", "Ask me"], ["denied", "Denied"]];
  const OWN = "own_names"; // opened only by itself, never as part of "all"
  // What "Set all to" covers. Denied means everything: that only takes away.
  const covered = (v, to) => v.permissions.filter((p) => p !== OWN || to === "denied");
  const OWN_WARNING = "The names of your own tags and albums then go to the company that runs the app. They may name real people or places. Hide the ones you want kept private first, under \"Tags hidden from every AI app\".";
  const RANK = { denied: 0, ask: 1, allowed: 2 };
  const TOOLS = {
    siftar_access: "Checked what it may do",
    list_tags: "Asked for tag names",
    count_tags: "Asked for counts",
    list_albums: "Asked for album names",
    request_permission: "Asked for a permission",
    list_own_names: "Asked for your own tag or album names",
    change_item_tags: "Asked to change tags on items",
    merge_tags: "Asked to merge tags",
    change_album_items: "Asked to change what's in an album",
    edit_album: "Asked to make or rename an album",
    list_changes: "Checked its changes",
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

  // "All: Allowed / Ask me / Denied", above a list of permissions.
  function setAll(fn) {
    return h("div.setall", { role: "group", "aria-label": "Set every permission" }, h("span.note", "Set all to"),
      ...SETTINGS.map(([k, label]) => { const b = btn(label, { kind: "g", onclick: () => fn(k, b, label) }); return b; }));
  }

  // How an answer to several at once went.
  const allLine = (r, word, more) => checkLine(r.left ? "warn" : "ok", `${num(r.done)} ${word}.`,
    r.left ? `${num(r.left)} couldn't be: the app may no longer do it, or a name in it is hidden now.` : more);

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
      checkLine("ok", "Never shared", "Pictures, file names, places, people, descriptions and text in pictures. There is no setting for them. An app also never sees which items a tag is on."),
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
        body: r.permission === OWN ? OWN_WARNING : `${r.connection} can then do this without asking. You can change it back at any time.`,
        ok: "Always allow",
      }, go);
    });
    const ids = (a) => a.map((r) => r.id);
    const some = v.requests.filter((r) => r.permission !== OWN);
    const uses = some.filter((r) => r.kind === "use");
    const every = (b, body, word) => act(b, slot, async () => { const r = await api("ai/requests", body); paint(r, "requests", allLine(r, word)); });
    const allOnce = uses.length > 1 ? btn("Allow all for an hour", { onclick: () => every(allOnce, { ids: ids(uses), answer: "once" }, "allowed for an hour") }) : null;
    const allAlways = some.length > 1 ? btn("Always allow all", { kind: "g", onclick: () => act(allAlways, slot, () => withPassword({
      title: "Always allow all of these?", body: `${some.map((r) => `${r.connection}: ${permName(r.permission)}`).filter((x, i, a) => a.indexOf(x) === i).join(". ")}. You can change it back at any time.`, ok: "Always allow",
    }, async (password) => { const r = await api("ai/requests", { ids: ids(some), answer: "always", password }); paint(r, "requests", checkLine("ok", "Allowed from now on.")); })) }) : null;
    const allDeny = btn("Deny all", { kind: "x", onclick: () => every(allDeny, { ids: ids(v.requests), answer: "deny" }, "denied") });
    return h("section.card", h("h2", "Waiting for your answer ", pill(num(v.requests.length), "warn")),
      v.requests.length > 1 ? h("div.setall", allOnce, allAlways, allDeny) : null,
      ...v.requests.map((r) => {
        const once = r.kind === "use" ? btn("Allow for an hour", { onclick: () => send(once, r, "once", "Allowed for an hour.") }) : null;
        const always = btn("Always allow", { kind: once ? "g" : undefined, onclick: () => send(always, r, "always", "Allowed from now on.") });
        const deny = btn("Deny", { kind: "x", onclick: () => send(deny, r, "deny", "Denied. It can't ask the same again for a day.") });
        return h("div.wait.airq", h("span.dot.warn"),
          h("div.t", h("b", permName(r.permission)),
            h("span", `${r.connection} asks ${r.kind === "use" ? "to do this" : "to always be allowed to do this"}, ${when(r.at)}.`),
            r.permission === OWN ? h("span.meta.warn", OWN_WARNING) : null,
            r.reason ? h("span.meta", "Reason, written by the AI: ", h("q", r.reason)) : null),
          h("div.acts", once, always, deny));
      }), slot);
  }

  // ----------------------------------------------------------------- changes

  const list = (a, word) => (a.length < 2 ? a.join("") : `${a.slice(0, -1).join(", ")} ${word} ${a[a.length - 1]}`);

  // One change in words. Every name comes from the checked change itself.
  function sentence(b) {
    const which = () => `items with ${list(b.with, "and")}${b.without.length ? `, but not ${list(b.without, "or")}` : ""}`;
    if (b.op === "merge") return b.tags.length === 1 ? `Turn the tag ${b.tags[0]} into ${b.into}` : `Merge the tags ${list(b.tags, "and")} into ${b.into}`;
    if (b.op === "album_new") return `Make a new album called ${b.to}`;
    if (b.op === "album_rename") return `Rename the album ${b.album} to ${b.to}`;
    if (b.op === "album_items") return b.do === "add" ? `Put ${which()} in the album ${b.album}` : `Take ${which()} out of the album ${b.album}`;
    const add = b.add.length ? `add ${list(b.add, "and")}` : "";
    const off = b.remove.length ? `take off ${list(b.remove, "and")}` : "";
    return `On ${which()}: ${[add, off].filter(Boolean).join(", and ")}`;
  }

  const STATES = {
    counting: ["Being counted"], waiting: ["Waits for you", "warn"], writing: ["Being made", "warn"], done: ["Done", "ok"], nothing: ["Nothing to change"],
    denied: ["Denied"], stopped: ["Stopped", "err"], expired: ["Waited too long"], undone: ["Undone"],
  };
  const sharedWith = (c) => (c.shared_people ? (c.shared_link ? "This album is shared with other people and has a public link: they will see these items." : "This album is shared with other people: they will see these items.") : c.shared_link ? "This album has a public link: anyone with it will see these items." : null);
  const byItem = (b) => ["tags", "album_items"].includes(b.op);

  function changesCard(v) {
    if (!v.changes.length) return slotFor("changes");
    const slot = slotFor("changes");
    const wait = v.changes.filter((c) => c.state === "waiting");
    const rest = v.changes.filter((c) => c.state !== "waiting");
    const send = (b, c, yes) => act(b, slot, async () => {
      const line = !yes ? checkLine("ok", "Denied.", "It can't ask for the same change again for a day.")
        : c.body.op === "merge" ? checkLine("ok", "Merged.", "A dry run is queued. Items change when you write it, on Jobs.")
          : checkLine("ok", "Approved.", "Siftar makes the change now. You can undo it in History.");
      paint(await api(`ai/changes/${c.id}`, { yes }), "changes", line);
    });
    const every = (b, yes) => act(b, slot, async () => {
      const large = wait.filter((c) => c.large).length;
      const merges = wait.filter((c) => c.body.op === "merge").length;
      const apart = wait.filter((c) => c.apart).length;
      const own = wait.filter((c) => c.own).length;
      const shared = wait.filter(sharedWith).length;
      if (yes && (large || merges || own || shared)) {
        const what = [large ? `${num(large)} large ${large === 1 ? "change" : "changes"}` : "", merges ? `${num(merges)} tag ${merges === 1 ? "merge" : "merges"} for all your servers` : "", apart ? `${num(apart)} that ${apart === 1 ? "joins" : "join"} tags you marked "Not the same"` : "", own ? `${num(own)} that ${own === 1 ? "uses" : "use"} your own tags or albums` : "", shared ? `${num(shared)} that ${shared === 1 ? "puts" : "put"} items in an album other people can see` : ""].filter(Boolean);
        if (!(await confirmDialog({ title: `Approve all ${num(wait.length)}?`, body: `This includes ${list(what, "and")}. Each one is in the list.`, ok: "Approve all" }))) return;
      }
      const r = await api("ai/changes", { ids: wait.map((c) => c.id), yes });
      paint(r, "changes", yes ? allLine(r, "approved", "Siftar makes the changes now. Merges queue a dry run for you to write, on Jobs.") : allLine(r, "denied"));
    });
    const allYes = btn("Approve all", { onclick: () => every(allYes, true) });
    const allNo = btn("Deny all", { kind: "x", onclick: () => every(allNo, false) });
    return h("section.card", h("h2", "Changes AI apps asked for ", wait.length ? pill(num(wait.length), "warn") : null),
      wait.length > 1 ? h("div.setall", allYes, allNo) : null,
      ...wait.map((c) => {
        const yes = btn("Approve", { onclick: () => send(yes, c, true) });
        const no = btn("Deny", { kind: "x", onclick: () => send(no, c, false) });
        return h("div.wait.airq", h("span.dot.warn"),
          h("div.t", h("b", `${sentence(c.body)}.`, c.large ? [" ", pill("Large change", "warn")] : null, c.own ? [" ", pill("Uses your own tags or albums", "warn")] : null),
            h("span", `${c.connection} asks, ${when(c.at)}. ${byItem(c.body) ? `${num(c.items)} ${c.items === 1 ? "item changes" : "items change"} on ${c.instance}.` : c.body.op === "merge" ? "For all your servers." : `On ${c.instance}.`}`),
            c.apart ? h("span.meta.warn", "You marked two of these tags as \"Not the same\" on the Tag map.") : null,
            sharedWith(c) ? h("span.meta.warn", sharedWith(c)) : null,
            c.reason ? h("span.meta", "Reason, written by the AI: ", h("q", c.reason)) : null),
          h("div.acts", yes, no));
      }),
      rest.length ? h("div.scroll", h("table",
        h("thead", h("tr", h("th", "When"), h("th", "Change"), h("th", "State"), h("th.r", ""))),
        h("tbody", ...rest.map((c) => {
          const undo = c.can_undo ? btn("Undo", { kind: "g", onclick: () => act(undo, slot, async () => {
            const yes = await confirmDialog({ title: "Take this merge back?", body: "The tags are separate again after the next tag run.", ok: "Undo" });
            if (yes) paint(await api(`ai/changes/${c.id}/undo`, {}), "changes", checkLine("ok", "Undone.", "Start a tag dry run on Jobs to put the tags back on items."));
          }) }) : null;
          return h("tr", h("td", when(c.at)), h("td", h("div", sentence(c.body)), h("div.note", c.connection, byItem(c.body) && c.items !== null ? `, ${num(c.items)} ${c.items === 1 ? "item" : "items"}` : "")),
            h("td", pill(...(STATES[c.state] || ["Unknown"]))),
            h("td.r", undo, c.job ? h("a", { href: `#/plan/${c.job}` }, `Job #${c.job}`) : null));
        })))) : null, slot);
  }

  // ------------------------------------------------------------- connections

  // Where an app that signs in stands, and a way to link it again.
  function linkRow(c, key, slot) {
    if (!c.link) return null;
    const again = btn("Link again", { kind: "g", onclick: () => act(again, slot, () => withPassword({
      title: `Link ${c.name} again?`, body: "For an hour, you can connect it from Claude again. The link you have now keeps working until the new one is made.", ok: "Link again",
    }, async (password) => {
      const r = await api(`ai/connections/${c.id}/link`, { password });
      paint(r, key, checkLine("ok", "Ready to link.", "Press Connect in Claude within the hour."));
      const now = r.connections.find((x) => x.id === c.id);
      if (now && now.link) await linkDialog(c.name, now.link.client_id, r);
    })) });
    const line = c.link.open_until
      ? checkLine("warn", c.link.linked ? "Linked. Can be linked again" : "Not linked yet", `Add it in Claude within the hour, with this client ID: ${c.link.client_id}`)
      : c.link.linked ? checkLine("ok", "Linked to Claude") : checkLine("warn", "Not linked", "Press Link again, then connect it from Claude.");
    return h("div", line, c.link.open_until ? null : h("div.head", again));
  }

  function connectionCard(v, c) {
    const key = `conn-${c.id}`;
    const slot = slotFor(key);
    const change = (p, to, el) => act(el, slot, async () => {
      const from = c.permissions[p];
      const save = async (password) => paint(await api(`ai/connections/${c.id}/permissions`, { permissions: { [p]: to }, password }), key, checkLine("ok", "Saved.", "It works from the app's next question on."));
      el.value = from; // until it is saved
      if (RANK[to] <= RANK[from]) return save();
      return withPassword({ title: "Give this app more access?", body: p === OWN ? `${c.name}: ${OWN_WARNING}` : `${c.name}: "${permName(p)}" becomes "${SETTINGS.find((s) => s[0] === to)[1]}".`, ok: "Save" }, save);
    });
    const all = (to, el, label) => act(el, slot, async () => {
      const most = covered(v, to);
      const permissions = Object.fromEntries(most.map((p) => [p, to]));
      const save = async (password) => paint(await api(`ai/connections/${c.id}/permissions`, { permissions, password }), key, checkLine("ok", "Saved.", "It works from the app's next question on."));
      if (most.every((p) => RANK[to] <= RANK[c.permissions[p]])) return save();
      return withPassword({ title: `Set everything to "${label}"?`, body: to === "allowed" ? `${c.name} can then see and change everything in this list without asking, except your own tags and albums. Large changes, and adding to an album other people can see, still ask you first.` : `${c.name}: every permission becomes "${label}", except the one for your own tags and albums.`, ok: "Save" }, save);
    });
    const off = btn("Disconnect", { kind: "x", onclick: () => act(off, slot, async () => {
      const yes = await confirmDialog({ title: `Disconnect ${c.name}?`, body: `${c.link ? "Its link" : "Its key"} stops working at once. To use the app again, add a new connection.`, ok: "Disconnect", danger: true });
      if (yes) paint(await api(`ai/connections/${c.id}/disconnect`, {}), "new", checkLine("ok", "Disconnected."));
    }) });
    return h("section.card", h("div.head", h("h2", c.name), h("div.end", off)),
      h("p.note", `Server: ${c.instance}. ${c.last_used ? `Last used ${when(c.last_used)}.` : "Not used yet."}`),
      linkRow(c, key, slot),
      setAll(all),
      h("div.perms", ...v.permissions.map((p) => {
        const id = `p-${c.id}-${p}`;
        return h("div.perm", h("label", { for: id }, h("b", permName(p)), h("span.note", PERMS[p] ? PERMS[p][1] : "")),
          picker(id, c.permissions[p], (to, el) => change(p, to, el)));
      })), slot);
  }

  // Buttons that copy a text, and the line that says how it went.
  function copier() {
    const said = h("p.note", { role: "status" });
    const copy = (what, text) => btn(`Copy ${what}`, { kind: "g", onclick: async () => {
      try { await navigator.clipboard.writeText(text); said.textContent = "Copied."; }
      catch { said.textContent = "Couldn't copy. Select it and copy it by hand."; }
    } });
    return [copy, said];
  }

  function linkDialog(name, id, v) {
    return new Promise((resolve) => {
      const url = `${v.public_url}/mcp`;
      const d = h("dialog.wide", { "aria-labelledby": "ai-l" });
      const [copy, said] = copier();
      const done = () => { d.close(); d.remove(); resolve(); };
      d.append(h("h2", { id: "ai-l" }, `Connect ${name}`),
        h("p.say", "In Claude, open Customize > Connectors and press Add custom connector. Enter this address, and the client ID as the OAuth client ID (it may be under Advanced settings). Leave the secret empty. Then press Connect: Claude opens Siftar, where you say yes."),
        h("p.note", "Address"), h("p.key", url),
        h("p.note", "Client ID"), h("p.key", id),
        h("div.head", copy("address", url), copy("client ID", id)), said,
        h("p.note", "You have an hour. After that, press Link again on this page."),
        h("div.end", btn("Done", { onclick: done })));
      d.addEventListener("cancel", (e) => { e.preventDefault(); done(); });
      document.body.appendChild(d);
      d.showModal();
    });
  }

  function keyDialog(name, key, v) {
    return new Promise((resolve) => {
      const url = `${v.public_url || location.origin}/mcp`;
      const d = h("dialog.wide", { "aria-labelledby": "ai-k" });
      const [copy, said] = copier();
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
    const how = h("select.in", { id: "ai-how" },
      h("option", { value: "key" }, "With a key: Claude Code and other apps"),
      h("option", { value: "sign", disabled: !v.can_sign_in }, "By signing in: Claude on the web or phone"));
    const howNote = v.can_sign_in ? null : h("p.note", "Claude on the web or phone needs Siftar at an https address that can be reached from the internet, set as [api] public_url in the settings file.");
    const chosen = Object.fromEntries(v.permissions.map((p) => [p, p === OWN ? "denied" : "ask"]));
    const ownNote = h("p.note.warn", { hidden: true, role: "status" }, OWN_WARNING);
    const b = h("button.btn", { type: "submit" }, "Add connection");
    const form = h("form.ed", { onsubmit: (e) => {
      e.preventDefault();
      act(b, slot, () => withPassword({ title: `Connect ${name.value.trim()}?`, body: how.value === "sign" ? "You get an address and a client ID to enter in Claude." : "You get a key to put in the AI app.", ok: "Add connection" }, async (password) => {
        const signs = how.value === "sign";
        const r = await api("ai/connections", { name: name.value, instance: server.value, permissions: chosen, signs_in: signs, password });
        if (signs) await linkDialog(name.value.trim(), r.connections.find((c) => c.id === r.connection).link.client_id, r);
        else await keyDialog(name.value.trim(), r.key, r);
        r.key = "";
        paint(r, "new", checkLine("ok", "Connection added."));
      }));
    } },
    h("div.g2", h("label.f", { for: "ai-name" }, "Name, for you to tell apps apart", name), h("label.f", { for: "ai-server" }, "Server it may see", server)),
    h("label.f", { for: "ai-how" }, "How it connects", how), howNote,
    setAll((to) => { for (const p of covered(v, to)) { chosen[p] = to; document.getElementById(`new-${p}`).value = to; } if (to === "denied") ownNote.hidden = true; }),
    h("div.perms", ...v.permissions.map((p) => {
      const id = `new-${p}`;
      return h("div.perm", h("label", { for: id }, h("b", permName(p)), h("span.note", PERMS[p] ? PERMS[p][1] : "")),
        picker(id, chosen[p], (to) => { chosen[p] = to; if (p === OWN) ownNote.hidden = to === "denied"; }));
    })), ownNote,
    h("p.note", "Allowed: it can, without asking. Ask me: each time waits here for your answer. Changes also show how many items they touch first. Denied: it can't, and can't ask."),
    h("div.head", b), slot);
    return card("Connect an AI app", form);
  }

  // ------------------------------------------------------------- hidden tags

  const PICK_SHOWN = 200;

  // Tick any number of Siftar's tags. Resolves to the ticked ones, or none.
  function pickDialog(tags) {
    return new Promise((resolve) => {
      const d = h("dialog.wide", { "aria-labelledby": "ai-pick" });
      const on = new Set();
      const box = h("div.picklist");
      const more = h("p.note", { role: "status" });
      const find = h("input.in", { id: "ai-find", type: "search", autocomplete: "off", oninput: () => draw() });
      const hits = () => { const q = find.value.trim().toLowerCase(); return tags.filter((t) => t.toLowerCase().includes(q)); };
      const add = btn("Add", { onclick: () => done([...on]) });
      const every = btn("Tick all shown", { kind: "g", onclick: () => { const a = hits(); const clear = a.every((t) => on.has(t)); a.forEach((t) => on[clear ? "delete" : "add"](t)); draw(); } });
      const done = (got) => { d.close(); d.remove(); resolve(got); };
      function count() {
        const a = hits();
        add.textContent = on.size ? `Add ${num(on.size)} ${on.size === 1 ? "tag" : "tags"}` : "Add";
        add.disabled = !on.size;
        every.textContent = a.length && a.every((t) => on.has(t)) ? "Untick these" : `Tick all ${num(a.length)}`;
        every.disabled = !a.length;
        more.textContent = !a.length ? "No tag matches." : a.length > PICK_SHOWN ? `The first ${num(PICK_SHOWN)} of ${num(a.length)} are listed. Type to find others.` : "";
      }
      function draw() {
        box.replaceChildren(...hits().slice(0, PICK_SHOWN).map((t) => h("label", h("input", { type: "checkbox", checked: on.has(t), onchange: (e) => { on[e.target.checked ? "add" : "delete"](t); count(); } }), t)));
        count();
      }
      d.append(h("h2", { id: "ai-pick" }, "Pick tags to hide"),
        h("p.say", "These are Siftar's tags that aren't hidden yet. Type your own Immich tags in the box yourself: Siftar doesn't keep a list of them."),
        h("label.f", { for: "ai-find" }, "Find", find), box, more,
        h("div.end", every, btn("Cancel", { kind: "g", onclick: () => done([]) }), add));
      d.addEventListener("cancel", (e) => { e.preventDefault(); done([]); });
      draw();
      document.body.appendChild(d);
      d.showModal();
    });
  }

  function hiddenCard(v) {
    const slot = slotFor("hidden");
    const tag = h("textarea.in", { id: "ai-tag", rows: "3", required: true, autocomplete: "off", spellcheck: "false" });
    const lines = () => [...new Set(tag.value.split("\n").map((t) => t.trim()).filter(Boolean))];
    const scope = h("select.in", { id: "ai-scope" }, h("option", { value: "items" }, "The tag and every item that has it"), h("option", { value: "name" }, "Only the tag's name"));
    const b = h("button.btn", { type: "submit" }, "Hide");
    const save = async (body, line) => paint(await api("ai/hidden", body), "hidden", checkLine("ok", line, "It holds for every AI app, from now on."));
    const pick = btn("Pick from a list", { kind: "g", onclick: () => act(pick, slot, async () => {
      const all = await Promise.all(v.servers.map((s) => api(`ai/preview?instance=${encodeURIComponent(s)}`)));
      const got = await pickDialog([...new Set(all.flatMap((p) => p.tags))].sort());
      if (got.length) { tag.value = [...new Set([...lines(), ...got])].join("\n"); tag.focus(); }
    }) });
    const form = h("form.ed", { onsubmit: (e) => {
      e.preventDefault();
      const tags = lines();
      act(b, slot, () => save({ tags, scope: scope.value }, tags.length === 1 ? "Hidden." : `${num(tags.length)} tags hidden.`));
    } },
    h("div.g2", h("label.f", { for: "ai-tag" }, "Tags, one on each line, written as in Immich", tag), h("label.f", { for: "ai-scope" }, "Hide", scope)),
    h("p.note", "To hide a whole group, enter only its first part, such as Scene."),
    h("div.head", b, pick));
    const ticked = new Set();
    const showAll = btn("Stop hiding ticked tags", { kind: "g", disabled: true, onclick: () => act(showAll, slot, () => withPassword({
      title: `Stop hiding ${num(ticked.size)} ${ticked.size === 1 ? "tag" : "tags"}?`, body: "AI apps that may see tag names can then see them.", ok: "Stop hiding",
    }, async (password) => paint(await api("ai/hidden/show", { ids: [...ticked], password }), "hidden", checkLine("ok", "No longer hidden.")))) });
    const tick = (x) => h("input", { type: "checkbox", "aria-label": `Tick ${x.tag}`, onchange: (e) => { ticked[e.target.checked ? "add" : "delete"](x.id); showAll.disabled = !ticked.size; } });
    const rows = v.hidden.map((x) => {
      const show = btn("Stop hiding", { kind: "g", onclick: () => act(show, slot, () => withPassword({
        title: `Stop hiding ${x.tag}?`, body: "AI apps that may see tag names can then see it.", ok: "Stop hiding",
      }, async (password) => paint(await api(`ai/hidden/${x.id}/show`, { password }), "hidden", checkLine("ok", "No longer hidden.")))) });
      return h("tr", v.hidden.length > 1 ? h("td.tick", tick(x)) : null, h("td", h("b", x.tag), x.matched === 0 ? h("div.note.warn", "No Immich tag had this name at the last count. Check the spelling.") : null),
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
      rows.length ? h("div.scroll", h("table", h("thead", h("tr", rows.length > 1 ? h("th", "") : null, h("th", "Tag"), h("th", "Hidden"), h("th.r", ""))), h("tbody", ...rows))) : h("p.note", "Nothing is hidden yet."),
      rows.length > 1 ? h("div.setall", showAll) : null,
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

  const parts = (v) => [switchCard(v), requestsCard(v), changesCard(v), ...v.connections.map((c) => connectionCard(v, c)), newCard(v), hiddenCard(v), logCard(v)].filter(Boolean);

  async function section() {
    root = h("div.sec");
    paint(await api("ai"));
    return [root];
  }

  // ------------------------------------------------- an app asks to be linked

  // "/link#/link/<what the app asked for>": /oauth/authorize sends the browser here.
  // The server checks all of it again; what is shown comes from the server.
  SCREENS.link = async (arg) => {
    const box = (...kids) => [h("div.sec", h("section.card", ...kids))];
    const closed = () => box(h("h2", "This link can't be used"),
      h("p.say", "It is too old, was used already, or isn't for a connection you made here. Nothing was connected."),
      h("p.note", "If you were connecting Claude: open Settings > AI access, press Link again at that connection, then Connect in Claude."),
      h("div.head", h("a.btn", { href: "#/settings/ai" }, "Open AI access")));
    let ask;
    try {
      const raw = atob(String(arg || "").replace(/-/g, "+").replace(/_/g, "/"));
      ask = JSON.parse(raw);
    } catch { return closed(); }
    let v;
    try { v = await api("ai/oauth/look", ask); } catch (err) {
      if (err.code === "unauthorised") throw err;
      return closed();
    }
    const go = (r) => location.replace(r.go);
    if (v.go) { go(v); return box(h("p.note", "Going back to Claude.")); }
    const slot = h("div.slot", { role: "status" });
    const yes = btn("Allow", { onclick: () => act(yes, slot, () => withPassword({
      title: `Link ${v.name}?`, body: `${v.to} can then use Siftar as set below, until you disconnect it.`, ok: "Allow",
    }, async (password) => go(await api("ai/oauth/allow", { ...ask, password })))) });
    const no = btn("Cancel", { kind: "g", onclick: () => act(no, slot, async () => go(await api("ai/oauth/deny", ask))) });
    return box(h("h2", `Let ${v.to} use Siftar?`),
      h("p.say", `This links your connection "${v.name}" to the Claude account you are signed in to there. Server: ${v.instance}.`),
      checkLine("warn", "Only go on if you just pressed Connect in Claude yourself", "If someone sent you a link to this page, press Cancel."),
      h("div.scroll", h("table", h("thead", h("tr", h("th", "It may"), h("th", "Setting"))),
        h("tbody", ...Object.entries(v.permissions).map(([p, s]) => h("tr", h("td", permName(p)), h("td", SETTINGS.find((x) => x[0] === s)[1])))))),
      h("p.note", "You can change these at any time in Settings > AI access."),
      h("div.head", yes, no), slot);
  };

  SETTINGS_SECTIONS.splice(2, 0, ["ai", "AI access", section]);
});
