/* The Photos page: which picture or video has which of Siftar's tags, and what
 * couldn't be read. Tags are corrected here too: what you pick is kept on this
 * page until you save it.
 *
 * Besides the marking screen (accuracy.js), this is the only place where Siftar
 * shows pictures. They are small copies from api/photos/pictures/<number>, held
 * in memory only. Tags, ids and pictures stay in this file: none of them goes
 * into the address, the tab's title or the browser's storage. */
"use strict";

(window.siftarPages = window.siftarPages || []).push((app) => {
  const { h, icon, btn, head, num, when, api, act, confirmDialog, errorLine, checkLine, instanceId, immichUrl, SCREENS, S } = app;
  const BLUR = "siftar.check.blur"; // localStorage: "1" when pictures start blurred, on Accuracy too
  const HIDE = "siftar.photos.hide"; // localStorage: "1" when no picture is shown or fetched
  const LOOK_MS = 400; // between two looks for pictures that aren't there yet
  const WAIT_MS = 4000; // between two looks while Siftar still sorts, or tries again
  const CHIPS = 24; // tags shown before you search
  const FOUND = 60; // tags shown for a search

  // What the page shows now. Kept while you visit another page.
  const P = { inst: "", tag: "", kind: "", sort: "unsure", page: 0, find: "", open: "" };
  // Corrections not saved yet: "item tag" -> { item, tag, on }. On this page only.
  const Q = new Map();
  const picked = new Map(); // selected items: id -> item
  const MOST = 1000; // items in one save, as the server has it (photos/fix.py)
  const SUGGEST = 14; // tags offered before you search for one to add

  // Why an item couldn't be read: what happened, and what to do.
  const WHY = {
    decode: ["Siftar can't open the file", "It may be damaged, or of a kind Siftar can't read. Check that it opens in Immich."],
    http_404: ["Immich couldn't find the file", "It may have been moved or deleted on the disk."],
    http_5xx: ["Immich answered with an error", "Often Immich couldn't make a preview of it. Check that it opens in Immich."],
    http_4xx: ["Immich refused to hand it over", "Check the API key's permissions in Immich."],
    bad_response: ["Immich sent something unexpected", "Check that it opens in Immich."],
    timeout: ["It took too long", "This often works on a later try. Very long videos may never finish in time."],
    connect: ["Siftar couldn't reach Immich", "This usually works on a later try."],
    too_large: ["The file is too large", "Siftar leaves out files this big."],
    model_output: ["The model gave no usable answer", "This usually works on a later try."],
  };
  const why = (code) => WHY[code] || ["Something went wrong", "Siftar doesn't know more about these. Try them again."];

  // Why there are no pictures on the page.
  const NO_PICTURES = {
    sorting: "The pictures come back once Siftar has looked at your models again. That takes a minute.",
    no_safety_model: "Pictures are only shown once a model with the child-safety labels has checked them. Switch one on in Models and look at your photos with it.",
    pictures_no_folder: "To show pictures here, Siftar needs a small folder in memory. The Accuracy page says what to add.",
    pictures_not_ram: "The folder for the pictures is on a disk, not in memory, so Siftar won't use it. The Accuracy page says what to add.",
  };

  const SURE = { low: "Not very sure", fair: "Fairly sure", high: "Sure" };
  const how = (t) => `${SURE[t.sure]}, ${Math.round(t.score * 100)}%`;

  const on = (key) => localStorage.getItem(key) === "1";
  const flip = (key) => localStorage.setItem(key, on(key) ? "0" : "1");
  const what = (n) => (P.kind === "image" ? (n === 1 ? "photo" : "photos")
    : P.kind === "video" ? (n === 1 ? "video" : "videos") : n === 1 ? "photo or video" : "photos and videos");

  function tabs(cur, failed, corrected) {
    const one = (key, label, href) => h("a", { href, class: key === cur ? "cur" : null, "aria-current": key === cur ? "page" : null }, label);
    return h("nav.tabs", { "aria-label": "Photos" },
      one("tags", "By tag", "#/photos"),
      one("failed", failed ? `Couldn't be read (${num(failed)})` : "Couldn't be read", "#/photos/failed"),
      one("fixes", corrected ? `Your corrections (${num(corrected)})` : "Your corrections", "#/photos/corrections"));
  }

  const inImmich = (id, url = immichUrl(P.inst)) => h("a.btn.g", { href: `${url}/photos/${id}`, target: "_blank", rel: "noreferrer" }, "Open in Immich", icon("out"));

  const tagsOf = (n) => `${num(n)} ${n === 1 ? "tag" : "tags"}`;
  const itemsOf = (n) => `${num(n)} ${n === 1 ? "item" : "items"}`;
  const cap = (s) => s.replace(/^./, (c) => c.toUpperCase());

  // Which items a correction left out, and why.
  function leftOut(c) {
    const isnt = (n) => `${num(n)} ${n === 1 ? "is" : "are"}`;
    return [
      c.assets_safety_skipped ? `${isnt(c.assets_safety_skipped)} kept back by the child-safety check.` : "",
      c.left_out_not_checked ? `${isnt(c.left_out_not_checked)} not checked for child safety yet.` : "",
      c.assets_left_alone ? `${isnt(c.assets_left_alone)} on your Leave alone list.` : "",
      c.left_out_changed_since ? `${num(c.left_out_changed_since)} changed in the meantime.` : "",
      c.tags_dropped_by_limit ? `${tagsOf(c.tags_dropped_by_limit)} would be more than Siftar puts on one item.` : "",
      c.tags_already_present ? `${tagsOf(c.tags_already_present)} you had given in Immich yourself already, so they stay yours.` : "",
    ].filter(Boolean);
  }

  // Works out what the changes would do, asks, and has them written. ``begun``
  // gets the job.
  function save(b, slot, changes, begun) {
    act(b, slot, async () => {
      const r = await api("photos/fixes", { instance: P.inst, changes });
      const c = r.counts;
      const off = c.tags_removed || 0;
      const add = c.tags_added || 0;
      const out = leftOut(c);
      const rate = S.status?.write_cap_per_minute;
      const yes = await confirmDialog({
        title: `${cap([off ? `take ${tagsOf(off)} off` : "", add ? `add ${tagsOf(add)}` : ""].filter(Boolean).join(" and "))}?`,
        body: [
          `This changes ${itemsOf(c.assets_changed)} in Immich.${rate && c.assets_changed > 2 * rate ? ` Siftar writes to ${num(rate)} a minute, so it takes about ${num(Math.ceil(c.assets_changed / rate))} minutes.` : ""}${r.later ? ` Siftar does ${num(MOST)} at a time: ${num(r.later)} more are left for another go.` : ""}`,
          out.length ? `Left out: ${out.join(" ")}` : null,
          "Siftar remembers each correction. Later runs won't put a tag back that you took off, or take off one you added. You can undo it under Your corrections.",
        ].filter(Boolean),
        ok: "Save to Immich",
      });
      if (!yes) { await api(`jobs/${r.job}/dismiss`, { dismissed: true }); return; }
      begun((await api(`jobs/${r.job}/write`, {})).job);
    });
  }

  // Waits for a job that writes corrections, then says how it went.
  function follow(job, root, slot, then) {
    const say = (...parts) => slot.replaceChildren(h("p.say", { role: "status" }, ...parts));
    let looks = 0;
    say("Saving to Immich…");
    async function look() {
      if (!root.isConnected) return;
      let j = null;
      try { j = await api(`jobs/${job}`); } catch { /* the next look tries again */ }
      const { done, total } = j?.progress || {};
      if (j?.state === "paused") say("Saving is paused. ", h("a", { href: `#/plan/${job}` }, "See why"));
      else if (j?.state === "pending" && looks > 5) say("Your corrections wait for another job to end. ", h("a", { href: "#/jobs" }, "See Jobs"));
      else if (total > 1) say(`Saving to Immich: ${num(done || 0)} of ${num(total)}. You can leave this page meanwhile.`);
      if (j && !["pending", "running", "paused"].includes(j.state)) {
        const c = j.counts || {};
        const did = [c.tags_removed ? `${tagsOf(c.tags_removed)} taken off` : "", c.tags_added ? `${tagsOf(c.tags_added)} added` : ""].filter(Boolean);
        if (j.state !== "done") say("Not everything was saved. ", h("a", { href: `#/plan/${job}` }, "See why"));
        else say(j.kind === "undo" ? "Undone." : did.length ? `Saved: ${did.join(", ")}.` : "Saved. Immich had it that way already.", " ", (j.kind === "undo" ? [] : leftOut(c)).join(" "));
        then();
        return;
      }
      looks += 1;
      setTimeout(look, looks < 15 ? LOOK_MS : WAIT_MS);
    }
    setTimeout(look, LOOK_MS); // the page may not be up yet
  }

  // A search box over tags, and the ones it finds as buttons.
  function chooser(tags, label, pick, sign = "plus") {
    const list = h("div.chips");
    const fill = (words) => {
      const got = tags.filter((t) => t.toLowerCase().includes(words)).slice(0, words ? FOUND : SUGGEST);
      list.replaceChildren(...got.map((t) => h("button.chip", { type: "button", title: t, onclick: () => pick(t) }, icon(sign), t.split("/").pop())),
        ...(got.length ? [] : [h("span.note", tags.length ? "No tag has that in its name." : "There is no other tag to pick.")]));
    };
    fill("");
    return [tags.length > SUGGEST ? h("label.search", icon("search"), h("input", { type: "search", placeholder: `Search ${num(tags.length)} tags`, "aria-label": label,
      oninput: (e) => fill(e.target.value.trim().toLowerCase()) })) : null, list];
  }

  function pickTag(title, note, tags, sign) {
    return new Promise((resolve) => {
      const d = h("dialog.wide.ph-dlg", { "aria-labelledby": "ph-d" });
      const done = (t) => { d.close(); d.remove(); resolve(t); };
      d.append(h("h2", { id: "ph-d" }, title), h("p.say", note), ...chooser(tags, title, done, sign).filter(Boolean),
        h("div.end", btn("Cancel", { kind: "g", onclick: () => done("") })));
      d.addEventListener("cancel", (e) => { e.preventDefault(); done(""); });
      document.body.append(d);
      d.showModal();
    });
  }

  // ---------------------------------------------------------------- pictures

  // Fetches pictures for the boxes that want one, and fills them as they come.
  function shelf(root) {
    const boxes = new Map(); // picture number -> the boxes that wait for it
    let timer = 0;

    function fill(box, n) {
      const img = h("img", { alt: "", draggable: "false", src: `api/photos/pictures/${n}` });
      img.addEventListener("load", () => {
        box.querySelector("img")?.remove();
        box.prepend(img);
        box.dataset.has = box.dataset.size;
      });
      img.addEventListener("error", () => gone(box));
      // It loads without being on the page yet, so an older one stays till then.
    }
    function gone(box) {
      if (!box.dataset.has) box.dataset.none = "1";
    }

    async function look() {
      timer = 0;
      if (!root.isConnected || !boxes.size) return;
      const ids = [...boxes.keys()];
      try {
        const r = await api(`photos/pictures?ids=${ids.slice(0, 60).join(",")}`);
        for (const n of ids.slice(0, 60)) {
          const state = r.pictures[n];
          if (state === "wait") continue;
          for (const box of boxes.get(n) || []) if (state === "ready") fill(box, n); else gone(box);
          boxes.delete(n);
        }
      } catch { /* the next look tries again */ }
      if (boxes.size && !timer) timer = setTimeout(look, LOOK_MS);
    }

    // want: id -> its box, several of them, or null to have it ready for later.
    async function ask(want, size) {
      if (on(HIDE) || !want.size) return;
      let r;
      try {
        r = await api("photos/pictures", { instance: P.inst, items: [...want.keys()], size });
      } catch {
        for (const box of [...want.values()].flat()) if (box) gone(box);
        return;
      }
      for (const [id, box] of [...want].flatMap(([k, b]) => [].concat(b).map((x) => [k, x]))) {
        if (!box) continue;
        box.dataset.size = size;
        const n = r.pictures[id];
        if (n === undefined) gone(box);
        else boxes.set(n, [...(boxes.get(n) || []), box]);
      }
      if (!timer) look();
    }
    return { ask };
  }

  // ------------------------------------------------------------------ by tag

  async function byTag() {
    const root = h("div.ph");
    const pics = shelf(root);
    const slot = h("div.slot");
    const dock = h("div.ph-dock");
    let v = null;
    let turn = 0;
    let timer = 0;
    let saving = 0; // the job that writes corrections now

    const query = (page) => ({ instance: P.inst, tag: P.tag || null, kind: P.kind || null, sort: P.sort, page });

    // Gets the list for what is chosen now. An answer that a later choice
    // overtook is dropped.
    async function load(then) {
      const mine = ++turn;
      clearTimeout(timer);
      root.classList.add("busy");
      try {
        const got = await api("photos/list", query(P.page));
        if (mine !== turn) return;
        v = got;
        P.page = v.page;
        paint();
        then?.();
      } catch (e) {
        if (mine !== turn) return;
        slot.replaceChildren(errorLine(e, () => { slot.replaceChildren(); load(then); }));
      } finally {
        if (mine === turn) {
          root.classList.remove("busy");
          if (v && (v.state === "sorting" || v.state === "leave_unread" || v.behind || v.pictures === "sorting")) again();
        }
      }
    }
    function again() {
      clearTimeout(timer);
      timer = setTimeout(() => {
        if (!root.isConnected) return;
        // Not while you type or look at one: the page would change under you.
        if (document.hidden || P.open || document.querySelector("dialog[open]") || document.activeElement?.matches("input")) again(); else load();
      }, WAIT_MS);
    }

    const pick = (change) => { if (!saving) slot.replaceChildren(); Object.assign(P, { page: 0, open: "" }, change); load(); };

    // A tag's last part is enough, unless two tags share it.
    function names() {
      const seen = {};
      for (const t of v.tags) { const l = t.tag.split("/").pop(); seen[l] = (seen[l] || 0) + 1; }
      return (tag) => { const l = tag.split("/").pop(); return seen[l] > 1 ? tag : l; };
    }

    function tagChips(name) {
      const chip = (tag, label, n) => h("button.chip", {
        type: "button", class: P.tag === tag ? "chip cur" : "chip", "aria-pressed": String(P.tag === tag),
        title: tag.includes("/") ? tag : undefined, onclick: () => pick({ tag }),
      }, `${label} `, h("span.n", num(n)));
      const words = P.find.trim().toLowerCase();
      const most = [...v.tags].sort((a, b) => b.items - a.items);
      let list = words ? most.filter((t) => t.tag.toLowerCase().includes(words)).slice(0, FOUND) : most.slice(0, CHIPS);
      const cur = v.tags.find((t) => t.tag === P.tag);
      if (cur && !list.includes(cur)) list = [cur, ...list];
      const more = words ? 0 : v.tags.length - list.length;
      return [chip("", "All with a tag", v.tagged), chip("none", "No tags", v.no_tags),
        ...list.map((t) => chip(t.tag, name(t.tag), t.items)),
        more > 0 ? h("span.note", `and ${num(more)} more: search for them`) : null,
        words && !list.length ? h("span.note", "No tag has that in its name.") : null];
    }

    function filters(name) {
      const chips = h("div.chips.ph-pick", ...tagChips(name));
      const find = v.tags.length > CHIPS ? h("label.search.ph-find", icon("search"),
        h("input", { type: "search", placeholder: `Search ${num(v.tags.length)} tags`, "aria-label": "Search tags", value: P.find,
          oninput: (e) => { P.find = e.target.value; chips.replaceChildren(...tagChips(name).filter(Boolean)); } })) : null;
      const kind = (key, label) => h("button", { type: "button", class: P.kind === key ? "chip cur" : "chip", "aria-pressed": String(P.kind === key), onclick: () => pick({ kind: key }) }, label);
      return [h("div.ph-bar", h("div.chips", { role: "group", "aria-label": "Show" }, kind("", "Everything"), kind("image", "Photos"), kind("video", "Videos")), find), chips];
    }

    // ---- corrections, not saved yet

    const key = (id, tag) => `${id} ${tag}`;
    const has = (item, tag) => item.tags.some((t) => t.tag === tag);
    const changes = (item) => [...Q.values()].filter((c) => c.item.id === item.id);

    function mark(item, tag, to) {
      if (!item.checked) return;
      if (has(item, tag) === to) Q.delete(key(item.id, tag));
      else Q.set(key(item.id, tag), { item, tag, on: to });
    }
    // Saved, or gone by itself since: nothing left to correct.
    function prune() {
      for (const item of v.items) {
        if (picked.has(item.id)) picked.set(item.id, item);
        for (const c of changes(item)) if (has(item, c.tag) === c.on || !item.checked) Q.delete(key(item.id, c.tag));
      }
    }
    // Shows what changed on the items, without touching the pictures.
    function touch(ids) {
      const name = names();
      const was = document.activeElement;
      const from = was?.closest(".ph-t, .ph-edit");
      const tag = was?.dataset.tag;
      for (const el of root.querySelectorAll(".ph-t")) {
        if (!ids.has(el.dataset.id)) continue;
        const item = v.items.find((i) => i.id === el.dataset.id);
        el.querySelector(".tags").replaceWith(tagRow(item, name));
        tick(el);
      }
      if (ids.has(P.open)) {
        const old = root.querySelector(".ph-edit");
        const item = v.items[at()];
        if (old && item) old.replaceWith(edit(item, name));
      }
      if (from && !was.isConnected) {
        const here = from.isConnected ? from : root.querySelector(".ph-edit");
        ([...here.querySelectorAll("[data-tag]")].find((b) => b.dataset.tag === tag) || here.querySelector("input, button"))?.focus({ preventScroll: true });
      }
      docked();
    }
    const flipTag = (item, tag, to) => { mark(item, tag, to); touch(new Set([item.id])); };

    function tagRow(item, name) {
      const mine = changes(item);
      const one = (tag, change) => {
        const cls = `tag${change ? (change.on ? " new" : " off") : tag === P.tag ? " on" : ""}`;
        if (!item.checked) return h("span", { class: cls, title: tag }, name(tag));
        const to = change ? !change.on : false;
        return h("span", { class: `${cls} x`, title: tag }, name(tag),
          h("button", { type: "button", "data-tag": tag, "aria-label": change ? (change.on ? `Don't add ${name(tag)}` : `Keep ${name(tag)}`) : `Take ${name(tag)} off`,
            onclick: () => flipTag(item, tag, to) }, icon(change && !change.on ? "undo" : "x")));
      };
      return h("div.tags", ...item.tags.map((t) => one(t.tag, mine.find((c) => c.tag === t.tag))),
        ...mine.filter((c) => c.on).map((c) => one(c.tag, c)),
        item.tags.length || mine.length ? null : h("span.note", "No tags"));
    }

    // The tags of the opened item, each with its button, and a way to add one.
    function edit(item, name) {
      const mine = changes(item);
      const row = (tag, text, label, to) => h("div.wait", h("div.t", h("b", { title: tag }, name(tag)), h("span", text)),
        item.checked ? h("button.btn.o", { type: "button", "data-tag": tag, onclick: () => flipTag(item, tag, to) }, label) : null);
      const list = item.tags.map((t) => {
        const c = mine.find((x) => x.tag === t.tag);
        const text = t.yours ? "Added by you" : t.score === null ? "No figure for this one" : how(t);
        return c ? row(t.tag, "Comes off when you save", "Keep it", true) : row(t.tag, text, "Take off", false);
      });
      const added = mine.filter((c) => c.on).map((c) => row(c.tag, "Goes on when you save", "Don't add", false));
      const free = addable().filter((t) => !has(item, t) && !mine.some((c) => c.tag === t));
      return h("div.ph-edit", h("div.ph-tags", ...list, ...added, list.length || added.length ? null : h("p.note", "Siftar has no tag on this one.")),
        item.checked ? h("div.ph-add", h("h3", "Add a missing tag"), ...chooser(free, "Search for a tag to add", (t) => flipTag(item, t, true)))
          : h("p.note", "Its tags can be corrected once a child-safety model has looked at it."));
    }
    // The tags used most come first.
    function addable() {
      const n = Object.fromEntries(v.tags.map((t) => [t.tag, t.items]));
      return [...v.can_add].sort((a, b) => (n[b] || 0) - (n[a] || 0) || a.localeCompare(b));
    }

    // ---- several at once

    let lastPick = -1;
    function pickItem(i, range) {
      const item = v.items[i];
      const to = !picked.has(item.id);
      const [a, b] = range && lastPick >= 0 ? [Math.min(i, lastPick), Math.max(i, lastPick)] : [i, i];
      for (const x of v.items.slice(a, b + 1)) if (x.checked) if (to && picked.size < MOST) picked.set(x.id, x); else if (!to) picked.delete(x.id);
      lastPick = i;
      ticks();
    }
    function tick(el) {
      const yes = picked.has(el.dataset.id);
      el.classList.toggle("picked", yes);
      el.querySelector(".pick")?.setAttribute("aria-checked", String(yes));
    }
    function ticks() { root.querySelectorAll(".ph-t").forEach(tick); docked(); }
    function markAll(tag, to) {
      for (const item of picked.values()) mark(item, tag, to);
      const ids = new Set(picked.keys());
      picked.clear();
      touch(ids);
      ticks();
    }

    function docked() {
      const name = names();
      const rows = [];
      const n = picked.size;
      const real = P.tag && P.tag !== "none";
      if (n) {
        const items = [...picked.values()];
        const onThem = [...new Set(items.flatMap((i) => i.tags.map((t) => t.tag)))].sort();
        const free = addable().filter((t) => !items.every((i) => has(i, t)));
        const page = v.items.filter((i) => i.checked);
        const whole = real && v.total > page.length && page.every((i) => picked.has(i.id));
        const all = `all ${num(v.total)}`;
        rows.push(h("div.row.sel", h("b", `${num(n)} selected`),
          real && items.some((i) => has(i, P.tag)) ? btn(`Take ${name(P.tag)} off`, { kind: "o", onclick: () => markAll(P.tag, false) }) : null,
          btn("Take a tag off…", { kind: "o", disabled: !onThem.length, onclick: async () => { const t = await pickTag("Take which tag off?", `It comes off the ${itemsOf(n)} you selected, where they have it.`, onThem, "x"); if (t) markAll(t, false); } }),
          btn("Add a tag…", { kind: "o", onclick: async () => { const t = await pickTag("Add which tag?", `It goes on the ${itemsOf(n)} you selected.`, free); if (t) markAll(t, true); } }),
          btn("Clear selection", { kind: "g", onclick: () => { picked.clear(); ticks(); } })));
        if (whole) {
          const every = (b, change) => save(b, slot, [{ every: P.tag, kind: P.kind || null, ...change }], begun);
          const off = btn(`Take ${name(P.tag)} off ${all}…`, { kind: "o", disabled: !!saving });
          off.addEventListener("click", () => every(off, { remove: [P.tag] }));
          const add = btn(`Add a tag to ${all}…`, { kind: "o", disabled: !!saving });
          add.addEventListener("click", async () => {
            const t = await pickTag("Add which tag?", `It goes on ${all} ${what(v.total)} tagged ${name(P.tag)}.`, addable().filter((x) => x !== P.tag));
            if (t) every(add, { add: [t] });
          });
          rows.push(h("div.row", h("span", `Or every one tagged ${name(P.tag)}, on all pages:`), off, add));
        }
      }
      if (Q.size) {
        const b = btn("Save to Immich…", { disabled: !!saving });
        b.addEventListener("click", () => {
          // Items with the same change go together.
          const same = new Map();
          for (const id of new Set([...Q.values()].map((c) => c.item.id))) {
            const mine = [...Q.values()].filter((c) => c.item.id === id);
            const add = mine.filter((c) => c.on).map((c) => c.tag).sort();
            const remove = mine.filter((c) => !c.on).map((c) => c.tag).sort();
            const k = JSON.stringify([add, remove]);
            if (!same.has(k)) same.set(k, { items: [], add, remove });
            same.get(k).items.push(id);
          }
          save(b, slot, [...same.values()], (job) => { Q.clear(); begun(job); });
        });
        rows.push(h("div.row.ready", h("span.say", h("b", `${num(Q.size)} ${Q.size === 1 ? "correction" : "corrections"} ready.`), " Nothing has changed in Immich yet."),
          btn("Clear", { kind: "g", onclick: () => { const ids = new Set([...Q.values()].map((c) => c.item.id)); Q.clear(); touch(ids); } }), b));
      }
      dock.replaceChildren(...rows);
      root.classList.toggle("docked", rows.length > 0);
    }

    function begun(job) {
      saving = job;
      picked.clear();
      ticks();
      touch(new Set(v.items.map((i) => i.id)));
      follow(job, root, slot, () => { saving = 0; load(); });
      slot.scrollIntoView({ block: "nearest" });
    }

    // How sure the models are, in words, of the tag you look at or of the
    // item's weakest one.
    function sure(item, name) {
      const t = P.tag && P.tag !== "none" ? item.tags.find((x) => x.tag === P.tag) : item.tags.find((x) => x.sure === "low");
      if (t?.yours) return "Added by you";
      if (!t || t.score === null) return "";
      return P.tag ? how(t) : `Not very sure about ${name(t.tag)}, ${Math.round(t.score * 100)}%`;
    }

    const kindOf = (item) => (item.type === "video" ? "video" : "photo");
    const at = () => v.items.findIndex((i) => i.id === P.open);

    function box(item, size) {
      const b = h("span.pic", { class: `pic ${size}${on(BLUR) ? " blur" : ""}` },
        item.type === "video" ? h("span.vid", icon("play"), "Video") : null);
      if (on(HIDE)) b.dataset.none = "hidden";
      else if (!item.checked || v.pictures) b.dataset.none = "1";
      return b;
    }

    function tile(item, i, name) {
      const pic = box(item, "tile");
      const text = sure(item, name);
      const el = h("div.ph-t", { "data-id": item.id, class: item.id === P.open ? "ph-t cur" : "ph-t" },
        h("button.open", { type: "button", "aria-label": `Open ${kindOf(item)} ${num(v.page * v.size + i + 1)}`, onclick: () => show(item.id) }, pic),
        item.checked ? h("button.pick", { type: "button", role: "checkbox", "aria-checked": "false", "aria-label": `Select ${kindOf(item)} ${num(v.page * v.size + i + 1)}`, onclick: (e) => pickItem(i, e.shiftKey) }, icon("check")) : null,
        tagRow(item, name),
        text ? h("p.note", text) : null,
        item.checked ? null : h("p.note", "Not checked for child safety yet, so no picture."));
      tick(el);
      return [el, pic];
    }

    function pager() {
      if (v.pages < 2) return null;
      const go = (d) => { P.page += d; P.open = ""; lastPick = -1; load(() => root.querySelector(".ph-say").scrollIntoView({ block: "start" })); };
      return h("div.ph-pager",
        btn("Previous page", { kind: "o", disabled: v.page === 0, onclick: () => go(-1) }),
        h("span.n", `Page ${num(v.page + 1)} of ${num(v.pages)}`),
        btn("Next page", { kind: "o", disabled: v.page + 1 >= v.pages, onclick: () => go(1) }));
    }

    // ---- one item, beside the others

    function show(id) {
      P.open = id;
      for (const t of root.querySelectorAll(".ph-t")) t.classList.toggle("cur", t.dataset.id === id);
      const old = root.querySelector(".ph-one");
      const one = id ? opened() : null;
      if (old) { if (one) old.replaceWith(one); else old.remove(); } else if (one) root.querySelector(".ph-g").append(one);
      root.querySelector(".ph-g").classList.toggle("with", Boolean(one));
      if (one) {
        one.focus({ preventScroll: true });
        root.querySelector(".ph-t.cur")?.scrollIntoView({ block: "nearest" });
      }
    }
    function close() {
      const id = P.open;
      show("");
      [...root.querySelectorAll(".ph-t")].find((t) => t.dataset.id === id)?.querySelector("button").focus();
    }
    function step(d) {
      const i = at() + d;
      if (i >= 0 && i < v.items.length) { show(v.items[i].id); return; }
      const page = v.page + d;
      if (page < 0 || page >= v.pages) return;
      P.page = page;
      load(() => { if (v.items.length) show(v.items[d > 0 ? 0 : v.items.length - 1].id); });
    }

    function opened() {
      const i = at();
      const item = v.items[i];
      if (!item) return null;
      const name = names();
      const pic = box(item, "large");
      const have = root.querySelector(".ph-t.cur img");
      if (have) { pic.append(have.cloneNode()); pic.dataset.has = "tile"; }
      if (!pic.dataset.none) {
        pics.ask(new Map([[item.id, pic]]), "large");
        const next = v.items[i + 1];
        if (next?.checked) pics.ask(new Map([[next.id, null]]), "large");
      }
      const first = v.page === 0 && i === 0;
      const last = v.page + 1 >= v.pages && i + 1 === v.items.length;
      return h("section.ph-one", { tabindex: "-1", "aria-label": "Opened item" },
        h("div.head", h("h2", `${item.type === "video" ? "Video" : "Photo"} ${num(v.page * v.size + i + 1)} of ${num(v.total)}`),
          h("div.end", h("button.icon-btn", { type: "button", "aria-label": "Close", onclick: close }, icon("x")))),
        pic,
        edit(item, name),
        h("div.gate", btn("Previous", { kind: "o", disabled: first, onclick: () => step(-1) }),
          btn("Next", { kind: "o", disabled: last, onclick: () => step(1) }), inImmich(item.id)),
        h("p.note.keys", "The arrow keys go to the previous and next one, Esc closes."));
    }

    // ---- the page

    function headline(name) {
      const n = h("b", `${num(v.total)} ${what(v.total)} ${P.tag === "none" ? "without a tag from Siftar." : P.tag ? `tagged ${name(P.tag)}.` : "with a tag from Siftar."}`);
      const order = P.tag === "none" ? null : h("label.ph-sort", { for: "ph-sort" }, "Order",
        h("select.in", { id: "ph-sort", onchange: (e) => pick({ sort: e.target.value }) },
          h("option", { value: "unsure", selected: P.sort === "unsure" }, "Least sure first"),
          h("option", { value: "new", selected: P.sort === "new" }, "Newest first")));
      return h("div.ph-say", h("p.say", n, P.tag === "none" || P.sort !== "unsure" ? "" : " The ones most likely to be wrong come first.",
        " Press the cross on a tag that is wrong. Open a picture to add a missing one."),
      v.items.some((i) => i.checked) ? btn("Select this page", { kind: "o", onclick: () => { for (const i of v.items) if (i.checked && picked.size < MOST) picked.set(i.id, i); ticks(); } }) : null, order);
    }

    function footnotes() {
      const { safety, left_alone: alone } = v.hidden;
      return [
        v.behind ? h("p.note", `${num(v.behind)} more ${v.behind === 1 ? "is" : "are"} still being sorted in. They show up by themselves.`) : null,
        h("p.note", "Only Siftar's own tags are shown here. Tags you gave in Immich yourself aren't."),
        safety ? h("p.note", `${num(safety)} ${safety === 1 ? "item isn't" : "items aren't"} shown because the child-safety check kept ${safety === 1 ? "it" : "them"} back. They get no tags from Siftar.`) : null,
        alone ? h("p.note", `${num(alone)} more ${alone === 1 ? "is" : "are"} on your `, h("a", { href: "#/settings/leave" }, "Leave alone list"), ".") : null,
        h("p.note.why", icon("shield"), h("span", "Only you see these pictures. They are small copies held in memory only, and dropped soon after you leave.")),
      ];
    }

    function top() {
      const redo = () => { paint(); };
      return head("Photos",
        btn(on(BLUR) ? "Stop blurring" : "Blur pictures", { kind: "o", disabled: on(HIDE), onclick: () => { flip(BLUR); redo(); } }),
        btn(on(HIDE) ? "Show pictures" : "Hide pictures", { kind: "o", onclick: () => { flip(HIDE); redo(); } }));
    }

    function paint() {
      const out = [top(), tabs("tags", v.failed, v.corrected), slot];
      let shown = false;
      if (v.state === "sorting") {
        out.push(h("section.card", h("p.say", "Siftar is getting this page ready. With thousands of photos, the first time can take a few minutes. It shows up by itself.")));
      } else if (v.state === "leave_unread") {
        out.push(h("section.card", h("p.say", "Nothing is shown until Siftar has read your ", h("a", { href: "#/settings/leave" }, "Leave alone list"), ". That takes a moment after you change it.")));
      } else if (v.state === "nothing" && !P.kind) {
        out.push(h("section.card.stack", h("p.say", v.behind ? "Siftar is sorting your photos in. They show up by themselves." : "Siftar hasn't looked at any photo here yet, so there is nothing to show."),
          v.behind ? null : h("div", h("a.btn", { href: "#/overview" }, "Tag your library"))));
      } else {
        shown = true;
        prune();
        const name = names();
        const want = new Map();
        const tiles = v.items.map((item, i) => {
          const [el, pic] = tile(item, i, name);
          if (!pic.dataset.none) want.set(item.id, pic);
          return el;
        });
        if (v.pictures && NO_PICTURES[v.pictures] && !on(HIDE)) out.push(checkLine("warn", "No pictures right now", NO_PICTURES[v.pictures]));
        out.push(...filters(name), headline(name),
          h("div.ph-g", h("div.ph-tiles", ...tiles)), pager(), ...footnotes());
        pics.ask(want, "tile").then(ahead);
      }
      root.replaceChildren(...out.filter(Boolean), dock);
      if (shown) docked(); else dock.replaceChildren();
      if (v.busy && !saving) { saving = v.busy.job; follow(saving, root, slot, () => { saving = 0; load(); }); if (shown) docked(); }
      if (P.open) show(at() >= 0 ? P.open : "");
    }

    // The next page's pictures, so turning the page is quick.
    async function ahead() {
      const mine = turn;
      if (on(HIDE) || v.pictures || v.page + 1 >= v.pages) return;
      try {
        const next = await api("photos/list", query(v.page + 1));
        if (mine === turn && root.isConnected) pics.ask(new Map(next.items.filter((i) => i.checked).map((i) => [i.id, null])), "tile");
      } catch { /* only a head start */ }
    }

    function keys(e) {
      if (!root.isConnected) { if (v) document.removeEventListener("keydown", keys); return; }
      if (!P.open || e.ctrlKey || e.metaKey || e.altKey || document.querySelector("dialog[open]")) return;
      if (e.target instanceof Element && e.target.matches("input, select, textarea")) return;
      if (e.key === "ArrowRight") step(1);
      else if (e.key === "ArrowLeft") step(-1);
      else if (e.key === "Escape") close();
      else return;
      e.preventDefault();
    }

    P.open = "";
    v = await api("photos/list", query(P.page));
    P.page = v.page;
    paint();
    if (v.state !== "ok" || v.behind || v.pictures === "sorting") setTimeout(again, 0);
    // Once it is on the page: the listener leaves by itself when it is gone.
    setTimeout(() => document.addEventListener("keydown", keys), 0);
    return [root];
  }

  // ---------------------------------------------------------- couldn't be read

  async function failed() {
    const root = h("div.ph");
    const slot = h("div.slot");
    const at = {}; // reason -> its page

    function until(iso) {
      const min = Math.max(1, Math.round((new Date(iso).getTime() - Date.now()) / 60000));
      return min < 90 ? `${num(min)} ${min === 1 ? "minute" : "minutes"}` : `${num(Math.round(min / 60))} hours`;
    }
    const tries = (n) => (n === 1 ? "Tried once" : n === 2 ? "Tried twice" : `Tried ${num(n)} times`);
    const state = (r) => (r.looked && r.gave_up ? `Every model has looked at it, but a later job gave up after ${num(r.tries)} ${r.tries === 1 ? "try" : "tries"}`
      : r.gave_up ? `Gave up after ${num(r.tries)} ${r.tries === 1 ? "try" : "tries"}`
      : r.next ? `${tries(r.tries)}, tries again in ${until(r.next)} or later` : `${tries(r.tries)}, tries again with the next look`);

    function again(b, body) {
      act(b, slot, async () => {
        const r = await api("photos/failed/retry", { instance: P.inst, ...body });
        await load();
        const rest = r.items - r.looks;
        slot.replaceChildren(h("p.say", { role: "status" },
          r.looks ? [`The models will look at ${r.looks === 1 ? "one" : num(r.looks)} again. Nothing is written to Immich by that. `, h("a", { href: "#/jobs" }, "See Jobs"), ". "] : null,
          rest ? `No model has to look at ${rest === 1 ? (r.looks ? "the other one" : "it") : r.looks ? `the other ${num(rest)}` : "them"} any more, so no job starts for ${rest === 1 ? "it" : "them"} now. The next dry run or real run takes ${rest === 1 ? "it" : "them"} along again.` : null));
      });
    }

    async function load(code) {
      const q = code ? `&code=${encodeURIComponent(code)}&page=${at[code]}` : "";
      paint(await api(`photos/failed?instance=${encodeURIComponent(P.inst)}${q}`), code);
    }

    function group(g, size) {
      const [title, help] = why(g.code);
      const all = btn(g.items === 1 ? "Try it again" : `Try these ${num(g.items)} again`, { kind: "o" });
      all.addEventListener("click", () => again(all, { code: g.code }));
      const turn = (d) => { at[g.code] = g.page + d; act(h("button"), slot, () => load(g.code)); };
      return h("section.card.stack", h("h2", `${title} (${num(g.items)})`), h("p.note", help), h("div", all),
        h("div", ...g.list.map((r, i) => {
          const one = btn("Try again", { kind: "g" });
          one.addEventListener("click", () => again(one, { items: [r.id] }));
          return h("div.wait.airq", h("div.t", h("b", `${r.type === "video" ? "Video" : "Photo"} ${num(g.page * size + i + 1)}`), h("span", state(r))),
            h("div.acts", inImmich(r.id), one));
        })),
        g.pages > 1 ? h("div.ph-pager", btn("Previous", { kind: "o", disabled: g.page === 0, onclick: () => turn(-1) }),
          h("span.n", `${num(g.page + 1)} of ${num(g.pages)}`),
          btn("Next", { kind: "o", disabled: g.page + 1 >= g.pages, onclick: () => turn(1) })) : null);
    }

    function paint(v) {
      const all = btn("Try them all again", { disabled: !v.total });
      all.addEventListener("click", () => again(all, {}));
      const kept = v.hidden ? h("p.note", `${num(v.hidden)} more ${v.hidden === 1 ? "isn't" : "aren't"} listed: the child-safety check or your Leave alone list keeps ${v.hidden === 1 ? "it" : "them"} out, and trying again doesn't change that.`) : null;
      root.replaceChildren(...[head("Photos", v.total > 1 ? all : null), tabs("failed", v.total, v.corrected),
        h("p.say", v.total
          ? [h("b", `${num(v.total)} ${v.total === 1 ? "item" : "items"} couldn't be read.`), v.unseen === v.total ? " A model still has to look at them, so they may miss tags."
            : v.unseen ? ` A model still has to look at ${num(v.unseen)} of them. The others failed in a later job, so they may miss tags too.`
              : " Every model has looked at them, but a later job, like tagging, failed on them. They may miss tags."]
          : "Everything Siftar looked at could be read."),
        v.looking ? h("p.note", h("a", { href: "#/jobs" }, v.looking === 1 ? "A job that looks at photos" : `${num(v.looking)} jobs that look at photos`), " runs or waits now. This list shrinks as it gets on.") : null,
        slot, v.reasons.length ? h("div.ph-why", ...v.reasons.map((g) => group(g, v.size))) : null, kept].filter(Boolean));
      clearTimeout(failed.timer);
      if (v.looking) failed.timer = setTimeout(function look() {
        if (!root.isConnected) return;
        if (document.hidden || Object.values(at).some(Boolean) || root.contains(document.activeElement)) { failed.timer = setTimeout(look, WAIT_MS); return; }
        load().catch(() => {});
      }, WAIT_MS);
    }

    await load();
    return [root];
  }

  // --------------------------------------------------------- your corrections

  async function corrections() {
    const root = h("div.ph");
    const pics = shelf(root);
    const slot = h("div.slot");
    let page = 0;
    let saving = 0;

    async function load() { paint(await api(`photos/fixes?instance=${encodeURIComponent(P.inst)}&page=${page}`)); }
    const settle = (job) => {
      saving = job;
      root.querySelectorAll("button.undo").forEach((b) => { b.disabled = true; });
      follow(job, root, slot, () => { saving = 0; load().catch(() => {}); });
    };

    function undo(b, r, name, one) {
      act(b, slot, async () => {
        const body = { instance: P.inst, id: r.id };
        const { says } = await api("photos/fixes/undo", body);
        const yes = await confirmDialog({
          title: says === "back" ? `Put ${name} back?` : says === "off" ? `Take ${name} off again?` : "Forget this correction?",
          body: says === "stays" ? `Nothing changes on this ${one} in Immich now. Later runs decide about ${name} here again.`
            : `This changes the ${one} in Immich. Later runs decide about ${name} here again.`,
          ok: "Undo it",
        });
        if (yes) settle((await api("photos/fixes/undo", { ...body, live: true })).job);
      });
    }

    function paint(v) {
      page = v.page;
      const want = new Map();
      const rows = v.items.map((r) => {
        const name = r.tag.split("/").pop();
        const one = r.type === "video" ? "video" : "photo";
        const pic = h("span.pic", { class: `pic small${on(BLUR) ? " blur" : ""}` });
        if (on(HIDE)) pic.dataset.none = "hidden"; else want.set(r.item, [...(want.get(r.item) || []), pic]);
        const b = btn("Undo…", { kind: "g", icon: "undo", disabled: !!saving });
        b.classList.add("undo");
        b.addEventListener("click", () => undo(b, r, name, one));
        return h("div.wait.airq", pic, h("div.t", h("b", { title: r.tag }, `${name} ${r.on ? "added" : "taken off"}`), h("span", `${cap(one)}, ${when(r.at)}`)),
          h("div.acts", inImmich(r.item), b));
      });
      const turn = (d) => { page += d; act(h("button"), slot, load); };
      root.replaceChildren(...[head("Photos"), tabs("fixes", v.failed, v.total),
        h("p.say", v.total ? "What you corrected. Siftar leaves these tags as you set them." : "Nothing corrected yet. Tags you take off or add show up here, each with an Undo."),
        slot, rows.length ? h("section.card", ...rows) : null,
        v.pages > 1 ? h("div.ph-pager", btn("Previous page", { kind: "o", disabled: page === 0, onclick: () => turn(-1) }),
          h("span.n", `Page ${num(page + 1)} of ${num(v.pages)}`), btn("Next page", { kind: "o", disabled: page + 1 >= v.pages, onclick: () => turn(1) })) : null,
        v.hidden ? h("p.note", `${num(v.hidden)} more ${v.hidden === 1 ? "isn't" : "aren't"} listed, because of the child-safety check or your Leave alone list.`) : null,
        v.total ? h("p.note", "To undo everything you saved in one go, use ", h("a", { href: "#/history" }, "History"), ".") : null].filter(Boolean));
      // One picture for each item, though it may stand here more than once.
      pics.ask(want, "tile");
      if (v.busy && !saving) settle(v.busy.job);
    }

    await load();
    return [root];
  }

  SCREENS.photos = (arg) => {
    const inst = instanceId();
    if (!inst) return [head("Photos"), h("p.say", "Add an Immich server first, in Settings.")];
    if (P.inst !== inst) Object.assign(P, { inst, tag: "", kind: "", page: 0, find: "", open: "" }, Q.clear(), picked.clear());
    if (arg === "corrections") return corrections();
    return arg === "failed" ? failed() : byTag();
  };
});
