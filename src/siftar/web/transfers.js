// Siftar's web page, Transfers: copy or move an album, or
// what has certain Siftar tags, to another Immich server.
//
// The worker reads the albums and tags to pick from, when New transfer opens. Their names
// are shown here only, to the person signed in. If the worker or Immich doesn't
// answer, the album's link still works.
"use strict";

(window.siftarPages = window.siftarPages || []).push((app) => {
  const { h, icon, btn, linkBtn, card, steadyHead, num, api, act, checkLine, instanceId, jobs, jobList, refresh, render, runCheck, CHECK_FAILS, SCREENS, S } = app;

  const UUID = /[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}/i;
  const MAX_SHOWN = 100; // rows at once; searching finds the rest
  const MAX_TAGS = 8; // as in transfer/spec.py
  const MAX_CARRY = 64;
  const POLL_MS = 700;
  const PATIENCE_MS = 25000;
  const PART = {
    source: ["Siftar isn't allowed to copy from", "Allow copying from"],
    target: ["Siftar isn't allowed to copy to", "Allow copying to"],
  };

  const servers = () => S.status.instances;
  const server = (id) => servers().find((i) => i.id === id);
  const wait = (ms) => new Promise((r) => setTimeout(r, ms));
  // A name as Siftar takes it for the copies: one line, 200 characters at most.
  const fit = (name) => [...(name || "").replace(/[\u0000-\u001f\u007f]+/g, " ").trim()].slice(0, 200).join("").trim();
  const note = (...kids) => h("p.note", ...kids);
  const problem = (...kids) => h("div.error", { role: "alert" }, icon("alert"), h("span", ...kids));

  // Let Siftar copy from or to a server: a test of it as it is saved, then the
  // same server with one more thing it may do. Settings lists it, with Undo.
  async function allow(id, role) {
    const res = await runCheck({ name: id });
    if (res.state === "waiting") return "Siftar's worker hasn't answered yet. It may be busy with a job. Try again when that is done.";
    if (res.state !== "ok") return CHECK_FAILS[res.code] || "The connection test didn't pass.";
    if (res.same && !(res.same.account && res.same.version)) return `${id} has changed since Siftar last used it. Look at it in Settings > Immich servers first.`;
    await api("servers", { name: id, check: res.id, roles: [...new Set([...server(id).roles, role])] });
    await refresh();
    return null;
  }

  // The first guess: from a server that is set up for it (the one picked at the
  // top, if it is), to another that is.
  function guess() {
    const may = (role, not) => servers().filter((i) => i.id !== not && i.roles.includes(role));
    const cur = instanceId();
    const from = (may("source").find((i) => i.id === cur) || may("source")[0] || server(cur) || servers()[0]).id;
    const to = (may("target", from)[0] || servers().find((i) => i.id !== from)).id;
    return [from, to];
  }

  function dialog() {
    return new Promise((resolve) => {
      const lists = {}; // server -> what the worker read
      let open = true;
      let album = null; // { id, name, items }; name is null for a link not in the list
      const tags = new Set(); // Siftar tags, when picking by tag
      const along = new Set(); // Siftar tags to put on the copies, if only some
      const steps = {}; // server -> how far tagging is there
      let named = false; // the album name on the target was typed by hand

      const pick = (id) => h("select.in", { id }, ...servers().map((i) => h("option", { value: i.id }, i.id)));
      const from = pick("tr-from");
      const to = pick("tr-to");
      [from.value, to.value] = guess();
      const turn = h("button.icon-btn", { type: "button", title: "Swap the two servers", "aria-label": "Swap the two servers" }, icon("swap"));
      const needs = h("div.slot");
      const find = h("input.in", { id: "tr-find", type: "text", autocomplete: "off", spellcheck: "false",
        maxlength: 2000, "aria-describedby": "tr-picked" });
      const findLabel = h("span");
      const box = h("div.albums");
      const picked = h("p.note", { id: "tr-picked", role: "status" });
      const into = h("input.in", { id: "tr-into", type: "text", maxlength: 200, autocomplete: "off", "aria-describedby": "tr-into-n" });
      const intoLabel = h("span");
      const intoNote = h("p.note", { id: "tr-into-n" });
      const how = (value, title, checked, name = "tr-how") => {
        const text = h("span.note");
        const el = h("label.cb", h("input", { type: "radio", name, value, checked }), h("span", h("b", title), text));
        return { el, text, input: el.querySelector("input") };
      };
      const copy = how("copy", "Copy", true);
      const move = how("move", "Move", false);
      const byAlbum = how("album", "An album", true, "tr-by");
      const byTags = how("tags", "By tag", false, "tr-by");
            const tagged = () => byTags.input.checked;
      const every = h("input", { type: "checkbox", id: "tr-every" });
      const everyRow = h("label.cb", every, h("span", h("b", "Only photos that have all of these tags")));
      const carry = h("select.in", { id: "tr-carry", "aria-describedby": "tr-carry-n" },
        h("option", { value: "all" }, "All of Siftar's tags"), h("option", { value: "some" }, "Only the tags I tick"), h("option", { value: "none" }, "No tags"));
      const carryNote = h("p.note", { id: "tr-carry-n" });
      const carryFind = h("input.in", { type: "text", autocomplete: "off", spellcheck: "false", maxlength: 200, placeholder: "Search", "aria-label": "Search the tags to copy" });
      const carryBox = h("div.albums.short", { role: "group", "aria-label": "Tags to copy" });
      const carrySome = h("div.slot", carryFind, carryBox);
      const hold = h("div.slot");
      const sum = h("p.say.tr-sum", { role: "status" });
      const slot = h("div.slot");
      const go = btn("Start dry run", { icon: "flask" });

      const d = h("dialog.wide.tr", { "aria-labelledby": "tr-t" });
      const close = (v) => { open = false; d.close(); d.remove(); resolve(v); };

      // -- the two servers

      function paintNeeds() {
        const out = [];
        if (from.value === to.value) out.push(problem("Pick two different servers."));
        else {
          for (const [role, id] of [["source", from.value], ["target", to.value]]) {
            const [lead, ask] = PART[role];
            if (!server(id).roles.includes(role)) out.push(needRole(role, id, lead, ask));
            else {
              const m = lists[id]?.missing;
              const gone = m ? [...m[role], ...(role === "source" && move.input.checked ? m.move : []), ...(role === "source" && (tagged() || carry.value !== "none") ? m.tags || [] : []), ...(role === "target" && carry.value !== "none" ? m.target_tags || [] : [])] : [];
              if (gone.length) out.push(needKey(id, gone));
            }
          }
        }
        needs.replaceChildren(...out);
      }

      function needRole(role, id, lead, ask) {
        const line = h("div.slot");
        if (server(id).source === "file") {
          return checkLine("warn", `${lead} ${id} yet`, h("span", `${id} is set in Siftar's settings file. Add "${role}" to its roles there and restart Siftar, or press Move to this page in `, h("a", { href: "#/settings/servers", onclick: () => close(null) }, "Settings > Immich servers"), "."));
        }
        const b = btn(`${ask} ${id}`, { kind: "g", icon: "check" });
        b.addEventListener("click", () => act(b, line, async () => {
          line.replaceChildren(note("Testing the connection…"));
          const why = await allow(id, role);
          if (!open) return;
          if (why) line.replaceChildren(problem(why));
          else paintNeeds();
        }));
        return checkLine("warn", `${lead} ${id} yet`, h("div.stack", h("span", "You can undo this in Settings > Immich servers."), b, line));
      }

      function needKey(id, gone) {
        const again = btn("Check again", { kind: "g", icon: "refresh", onclick: () => load(id, true) });
        return checkLine("warn", `The API key of ${id} can't do everything this needs`,
          h("div.stack", h("span", "In Immich, open Account settings > API keys, edit Siftar's key and tick: ", h("b", gone.join(", ")), "."), again));
      }

      // -- the albums

      async function load(id, again) {
        if (!again && lists[id]) return;
        const mine = { state: "wanted" };
        lists[id] = mine;
        paint();
        const until = Date.now() + PATIENCE_MS;
        let v = null;
        try {
          v = await api("transfers/albums", { instance: id });
          while (open && v.state === "wanted" && Date.now() < until) {
            await wait(POLL_MS);
            v = await api(`transfers/albums?instance=${encodeURIComponent(id)}`);
          }
          if (v.state === "wanted") v = { state: "late" };
        } catch {
          v = { state: "late" };
        }
        if (!open || lists[id] !== mine) return;
        lists[id] = v;
        paint();
      }

      const title = (a) => a.name || "Album without a name";

      function choose(a) {
        album = a;
        fillName();
        paintPicked();
        slot.replaceChildren();
      }

      function row(a) {
        const r = h("input", { type: "radio", name: "tr-album", value: a.id, checked: album?.id === a.id, disabled: a.left_alone });
        r.addEventListener("change", () => choose(a));
        const count = a.items === null ? "" : `${num(a.items)} ${a.items === 1 ? "item" : "items"}`;
        return h("label.al", r, h("b", title(a)), h("span.note", a.left_alone ? "On your Leave alone list" : count));
      }

      function tagRow(t, set, most) {
        const r = h("input", { type: "checkbox", value: t, checked: set.has(t) });
        r.addEventListener("change", () => {
          if (r.checked && set.size >= most) {
            r.checked = false;
            slot.replaceChildren(problem(`Tick ${most} tags at most.`));
            return;
          }
          if (r.checked) set.add(t);
          else set.delete(t);
          fillName();
          paintPicked();
          slot.replaceChildren();
        });
        const cut = t.lastIndexOf("/");
        return h("label.al", r, h("b", t.slice(cut + 1)), h("span.note", t.slice(0, cut)));
      }

      const paintTags = () => paintTagBox(box, find, tags, MAX_TAGS);

      function paintTagBox(box, find, set, most) {
        const v = lists[from.value] || {};
        if (!v.state || v.state === "wanted") {
          box.replaceChildren(h("div.skel", { "aria-hidden": "true" }), h("p.vh", "Reading Siftar's tags"));
          return;
        }
        if (!v.tags) {
          const why = v.state === "late" ? "Siftar's worker hasn't answered. Check that it is running."
            : v.code === "identity_changed" ? `${from.value} has changed since Siftar last used it. Look at it in Settings > Immich servers.`
              : v.missing?.tags?.length ? "The API key can't read tags (tag.read)."
                : CHECK_FAILS[v.code] || "Siftar couldn't read them.";
          box.replaceChildren(checkLine("warn", "The tags can't be listed", h("div.stack", h("span", why),
            btn("Try again", { kind: "g", icon: "refresh", onclick: () => load(from.value, true) }))));
          return;
        }
        const q = find.value.trim().toLowerCase();
        const hits = v.tags.filter((t) => t.toLowerCase().includes(q));
        box.replaceChildren(...hits.slice(0, MAX_SHOWN).map((t) => tagRow(t, set, most)),
          hits.length > MAX_SHOWN ? note(`${num(hits.length - MAX_SHOWN)} more. Type part of the name to find one.`)
            : hits.length ? "" : note(v.tags.length ? "No tag has that in its name." : `Siftar has made no tags on ${from.value} yet.`));
      }

      // The album for the copies is named after what was picked, until it is typed by hand.
      function fillName() {
        if (!named) into.value = fit(tagged() ? [...tags].map((t) => t.split("/").pop()).join(" + ") : album?.name);
      }

      function paintBy() {
        findLabel.textContent = tagged() ? "Tags" : "Album";
        find.placeholder = tagged() ? "Search" : "Search, or paste the album's link";
        box.setAttribute("role", tagged() ? "group" : "radiogroup");
        box.setAttribute("aria-label", tagged() ? "Tags" : "Albums");
      }

      function paintList() {
        if (tagged()) paintTags();
        else paintAlbums();
      }

      function paintAlbums() {
        const v = lists[from.value] || {};
        const text = find.value.trim();
        const link = UUID.exec(text)?.[0].toLowerCase();
        const all = v.albums || [];
        if (link) {
          const known = all.find((a) => a.id === link);
          if (known ? !known.left_alone : true) {
            if (album?.id !== link) choose(known || { id: link, name: null, items: null });
            else if (known && album.name === null) choose(known); // the list came after the link
          } else choose(null);
          box.replaceChildren(...(known ? [row(known)] : [note(v.state === "wanted" ? "Looking for it…" : "Siftar will use the album at this link.")]));
          return;
        }
        if (album && album.name === null && !all.some((a) => a.id === album.id)) choose(null); // its link was taken out
        if (v.state === "ok") {
          const q = text.toLowerCase();
          const hits = all.filter((a) => title(a).toLowerCase().includes(q));
          box.replaceChildren(...hits.slice(0, MAX_SHOWN).map(row),
            hits.length > MAX_SHOWN ? note(`${num(hits.length - MAX_SHOWN)} more. Type part of the name to find one.`)
              : hits.length ? "" : note(all.length ? "No album has that in its name." : `You have no albums on ${from.value}.`));
          return;
        }
        if (!v.state || v.state === "wanted") {
          box.replaceChildren(h("div.skel", { "aria-hidden": "true" }), h("p.vh", "Reading your albums"));
          return;
        }
        const why = v.state === "late" ? "Siftar's worker hasn't answered. Check that it is running."
          : v.code === "identity_changed" ? `${from.value} has changed since Siftar last used it. Look at it in Settings > Immich servers.`
            : v.missing?.source.includes("album.read") ? "The API key can't read albums (album.read)."
              : CHECK_FAILS[v.code] || "Siftar couldn't read the albums.";
        box.replaceChildren(checkLine("warn", "Your albums can't be listed", h("div.stack",
          h("span", `${why} You can still paste the album's link: open the album in Immich and copy the address from your browser.`),
          btn("Try again", { kind: "g", icon: "refresh", onclick: () => load(from.value, true) }))));
      }

      function paintPicked() {
        const src = from.value;
        const dst = to.value;
        const some = tagged() ? tags.size : album;
        picked.textContent = tagged()
          ? tags.size ? `Picked: ${[...tags].join(", ")}.` : ""
          : !album ? "" : album.name === null ? "Picked: the album at this link." : `Picked: ${title(album)}.`;
        intoLabel.textContent = `Album on ${dst} for the copies`;
        const name = into.value.trim();
        const same = name ? (lists[dst]?.albums || []).filter((a) => fit(a.name) === name) : [];
        intoNote.textContent = !name && !some ? `Filled in with the ${tagged() ? "tag's" : "album's own"} name once you pick one.`
          : !name ? `Left empty, the photos go to ${dst} without an album.`
          : same.some((a) => a.copies) ? `Siftar adds them to the album it made on ${dst} before.`
            : same.length ? `${dst} already has an album with this name. Siftar leaves that one alone and makes a second one.`
              : `Siftar makes this album on ${dst}.`;
        everyRow.hidden = !tagged() || tags.size < 2;
        carrySome.hidden = carry.value !== "some";
        carryNote.textContent = carry.value === "none" ? `The copies arrive on ${dst} without tags.`
          : "Tags you made yourself in Immich aren't copied.";
        paintSum(src, dst, name);
        copy.text.textContent = `Everything on ${src} stays as it is.`;
        move.text.textContent = `Each original goes to the trash on ${src} once its copy checks out. You type the name ${dst} before it runs.`;
      }

      // One plain sentence of what the button is about to preview.
      function paintSum(src, dst, name) {
        const list = [...tags].map((t) => t.split("/").pop());
        const what = tagged() ? list.length ? `what is tagged ${list.join(every.checked ? " and " : " or ")}` : ""
          : album ? album.name === null ? "the album at this link" : `the album "${title(album)}"` : "";
        const with_ = carry.value === "all" ? "with Siftar's tags" : carry.value === "some" && along.size ? `with ${num(along.size)} of Siftar's tags` : "without tags";
        sum.textContent = !what || src === dst ? "" : `${move.input.checked ? "Moves" : "Copies"} ${what} from ${src} to ${dst}, ${with_}${name ? `, into "${name}"` : ""}.`;
      }

      // Tagging that isn't finished on the source: a transfer only knows the tags written by now.
      function paintWait() {
        const v = steps[from.value];
        const uses = tagged() || carry.value !== "none";
        const go_ = h("a", { href: "#/overview", onclick: () => close(null) }, "See Overview");
        const text = !v || !uses ? null
          : ["running", "writing"].includes(v.next) ? "The transfer waits in the queue until that is done."
            : v.next === "review" ? "New tags are ready but not written to Immich yet. Write them first, or this transfer won't see them."
              : ["paused", "stopped"].includes(v.next) || (v.next === "start" && v.found?.at) ? "Some photos may not have their tags yet. Finish tagging first, or run the transfer again later: it adds what is missing."
                : null;
        hold.replaceChildren(...(text ? [checkLine("warn", `Tagging on ${from.value} ${v.next === "running" || v.next === "writing" ? "is running" : "isn't finished"}`, h("span", `${text} `, go_))] : []));
      }

      async function loadSteps(id) {
        try { steps[id] = await api(`steps?instance=${encodeURIComponent(id)}`); } catch { return; }
        if (open) paintWait();
      }

      function paint() {
        paintWait();
        if (carry.value === "some") paintTagBox(carryBox, carryFind, along, MAX_CARRY);
        paintNeeds();
        paintBy();
        paintList();
        paintPicked();
      }

      function serversChanged() {
        slot.replaceChildren();
        paint();
        loadSteps(from.value);
        if (from.value !== to.value) for (const id of [from.value, to.value]) load(id);
      }
      function sourceChanged() {
        tags.clear();
        along.clear();
        choose(null);
        find.value = "";
        serversChanged();
      }

      from.addEventListener("change", sourceChanged);
      to.addEventListener("change", serversChanged);
      turn.addEventListener("click", () => {
        [from.value, to.value] = [to.value, from.value];
        sourceChanged();
      });
      find.addEventListener("input", paintList);
      into.addEventListener("input", () => { named = into.value.trim() !== ""; paintPicked(); });
      for (const x of [copy, move]) x.input.addEventListener("change", () => { paintNeeds(); paintPicked(); });
      every.addEventListener("change", paintPicked);
      carryFind.addEventListener("input", () => paintTagBox(carryBox, carryFind, along, MAX_CARRY));
      carry.addEventListener("change", () => {
        if (carry.value === "some" && !along.size) for (const t of tags) along.add(t);
        slot.replaceChildren();
        paint();
      });

      for (const x of [byAlbum, byTags]) {
        x.input.addEventListener("change", () => {
          find.value = "";
          fillName();
          slot.replaceChildren();
          paint();
        });
      }

      go.addEventListener("click", () => {
        const stop = (text, el) => { slot.replaceChildren(problem(text)); el?.focus(); };
        if (from.value === to.value) return stop("Pick two different servers.", to);
        if (!server(from.value).roles.includes("source") || !server(to.value).roles.includes("target")) return stop("Allow the copying first, at the top.", needs.querySelector("button"));
        if (tagged() && !tags.size) return stop("Tick at least one tag.", find);
        if (!tagged() && !album) return stop("Pick an album, or paste its link.", find);
        if (carry.value === "some" && !along.size) return stop("Tick the tags to copy, or pick No tags.", carry);
        return act(go, slot, async () => {
          const body = { kind: "transfer", source: from.value, instance: to.value, ...(tagged() ? { tags: [...tags] } : { album: album.id }) };
          if (tagged() && tags.size > 1 && !every.checked) body.match = "any";
          if (carry.value !== "none") body.carry = carry.value === "all" ? "all" : [...along];
          if (move.input.checked) body.mode = "move";
          if (into.value.trim()) body.into = into.value.trim();
          const r = await api("jobs", body);
          close(r.job);
        });
      });

      d.append(
        h("h2", { id: "tr-t" }, "Copy or move photos"),
        h("div.tr-two", h("label.f", { for: "tr-from" }, "From", from), turn, h("label.f", { for: "tr-to" }, "To", to)),
        needs,
        h("fieldset.roles.tr-by", h("legend", "Which photos and videos"), byAlbum.el, byTags.el),
        h("label.f", { for: "tr-find" }, findLabel, find),
        box, picked, everyRow, hold,
        h("label.f", { for: "tr-carry" }, "Tags on the copies", carry),
        carryNote, carrySome,
        h("details.fold", h("summary", "Album name, copy or move"),
          h("label.f", { for: "tr-into" }, intoLabel, into),
          intoNote,
          h("fieldset.roles", h("legend", "Copy or move"), copy.el, move.el)),
        slot, sum,
        h("p.note", "First comes a dry run: it counts what would happen and changes nothing."),
        h("div.end", btn("Cancel", { kind: "g", onclick: () => close(null) }), go));
      d.addEventListener("cancel", (e) => { e.preventDefault(); close(null); });
      document.body.appendChild(d);
      d.showModal();
      find.focus();
      serversChanged();
    });
  }

  SCREENS.transfers = async () => {
    const two = servers().length > 1;
    const list = (await jobs()).filter((j) => j.kind === "transfer");
    const out = [
      steadyHead("Transfers", btn("New transfer", {
        icon: "plus", disabled: !two,
        onclick: async () => {
          const id = await dialog();
          if (id) location.hash = `#/plan/${id}`;
          else render(false);
        },
      })),
      h("p.say", "Copy or move an album, or everything with certain Siftar tags, from one Immich server to another. Each copy is checked against the original. A copy leaves the source alone. A move sends each original to the source's trash once its copy checks out."),
    ];
    if (!two) {
      out.push(card("Add a second server first",
        h("p.say", "A transfer goes from one Immich server to another, and Siftar knows only one so far."),
        h("div.head", linkBtn("Add a server", "#/settings/servers", "g"))));
    }
    out.push(h("h2.vh", "Your transfers"), ...jobList(list, "No transfers yet."));
    out.push(h("p.note", "Not copied: tags you made yourself in Immich, locked-folder items, the moving part of live photos, face names, stacks and sharing. Undo moves Siftar's copies to the target's trash and, for a move, takes the originals back out of the source's trash."));
    return out;
  };
});
