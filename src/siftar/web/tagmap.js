/* The Tag map page: every tag as a zoomable mind map, and as a list.
 * Loaded before app.js, which hands over its helpers ("kit"). Nothing here
 * comes from other sites, names are put on the page as text only, and they
 * never go in the address bar.
 *
 * Places are worked out from the groups and names alone, never by a
 * simulation, so a tag stays where it was after a merge and on the next visit.
 */
"use strict";

window.SiftarTagMap = (() => {
  const VIEW = "siftar.tagmap"; // localStorage: where the map was left, and map or list
  const CW = 292, CH = 88;      // the room one tag gets, in map units (pixels at zoom 1)
  const PW = 150, PH = 30;      // the tag's own pill
  const PER_CLUSTER = 36;
  const PILLS = 0.55;           // from this zoom, tags are pills with their labels
  const MAX_ZOOM = 2.2;
  const ROWS = 100;             // list rows shown at a time
  const HUES = [96, 24, 262, 205, 340, 48, 290, 150, 228, 8, 185, 312];

  const nf = new Intl.NumberFormat();
  const num = (n) => nf.format(n);
  const byName = new Intl.Collator("en", { numeric: true, sensitivity: "base" }).compare;
  // Puts these in place of what is there; lists inside lists are fine.
  const fill = (el, ...kids) => el.replaceChildren(...kids.flat(Infinity).filter((x) => x !== null && x !== undefined && x !== false));
  const clamp = (v, a, b) => Math.min(b, Math.max(a, v));

  // ----------------------------------------------------------------- places

  // Puts circles around the one in the middle (the first), each as near to it
  // as it fits, in the order given.
  function pack(cs, gap) {
    const TURNS = 60;
    if (!cs.length) return 0;
    cs[0].x = 0; cs[0].y = 0;
    let reach = cs[0].r;
    for (let i = 1; i < cs.length; i++) {
      const c = cs[i];
      let best = Infinity, bx = 0, by = 0;
      for (let j = 0; j < i; j++) {
        const p = cs[j], d = p.r + c.r + gap;
        const pd = Math.hypot(p.x, p.y);
        if (pd - d >= best) continue;
        for (let t = 0; t < TURNS; t++) {
          const a = (t / TURNS) * Math.PI * 2 + i * 0.7;
          const x = p.x + Math.cos(a) * d, y = p.y + Math.sin(a) * d;
          const far = x * x + y * y;
          if (far >= best * best) continue;
          let free = true;
          for (let k = 0; k < i; k++) {
            const q = cs[k], m = q.r + c.r + gap - 0.01;
            const dx = q.x - x, dy = q.y - y;
            if (dx * dx + dy * dy < m * m) { free = false; break; }
          }
          if (free) { best = Math.sqrt(far); bx = x; by = y; }
        }
      }
      c.x = bx; c.y = by;
      reach = Math.max(reach, best + c.r);
    }
    return reach;
  }

  // n places in a round patch, row by row so names read in order. Every other
  // row is moved half a place along, so the patch looks even from far away.
  function honeycomb(n) {
    if (n === 1) return [[0, 0]];
    for (let r = CH; ; r += CH / 4) {
      const out = [], rows = Math.floor(r / CH);
      for (let i = -rows; i <= rows; i++) {
        const half = Math.sqrt(r * r - i * i * CH * CH), off = i % 2 ? CW / 2 : 0;
        for (let x = -Math.floor((half + off) / CW) * CW + off; x <= half + 1; x += CW) if (Math.abs(x) <= half + 1) out.push([x, i * CH]);
      }
      if (out.length < n) continue;
      // Too many: leave out the ones furthest from the middle.
      const far = out.map(([x, y], i) => [Math.hypot(x, y), i]).sort((a, b) => a[0] - b[0] || a[1] - b[1]).slice(0, n);
      const keepers = new Set(far.map((f) => f[1]));
      return out.filter((_, i) => keepers.has(i));
    }
  }

  // Tags under one group: those with a third part in their path sit together
  // (Animal/Dog/...), the rest in alphabetical runs.
  function clustersOf(tags) {
    const subs = new Map(), plain = [];
    const deep = new Set(tags.filter((t) => t.parts.length > 2).map((t) => t.parts[1]));
    for (const t of tags) {
      if (deep.has(t.parts[1])) {
        if (!subs.has(t.parts[1])) subs.set(t.parts[1], []);
        subs.get(t.parts[1]).push(t);
      } else plain.push(t);
    }
    const out = [];
    const cut = (list, name) => {
      const n = Math.ceil(list.length / PER_CLUSTER);
      const size = Math.ceil(list.length / n);
      for (let i = 0; i < list.length; i += size) {
        const part = list.slice(i, i + size);
        const from = (part.find((t) => !name || t.parts.length > 2) || part[0]).leaf.slice(0, 2), to = part[part.length - 1].leaf.slice(0, 2);
        const run = from === to ? from : `${from} \u2013 ${to}`;
        out.push({ name: name ? (n > 1 ? `${name} (${run})` : name) : n > 1 ? run : "", tags: part });
      }
    };
    if (plain.length) cut(plain, "");
    for (const [name, list] of [...subs].sort((a, b) => byName(a[0], b[0]))) cut(list, name);
    return out;
  }

  function layout(tags) {
    const groups = new Map();
    for (const t of tags) {
      if (!groups.has(t.group)) groups.set(t.group, []);
      groups.get(t.group).push(t);
    }
    const gs = [...groups].map(([name, list]) => {
      list.sort((a, b) => byName(a.name, b.name));
      const clusters = clustersOf(list).map((c) => {
        const spots = honeycomb(c.tags.length);
        return { ...c, spots, r: Math.max(...spots.map(([x, y]) => Math.hypot(Math.abs(x) + CW / 2, Math.abs(y) + CH / 2))) + 14 };
      });
      // A small group is one patch in the middle, with its name on the rim,
      // so nothing is drawn that has no tags in it.
      if (clusters.length === 1) {
        const c = clusters[0], hub = 58;
        c.x = 0; c.y = 0;
        return { name, tags: list, clusters, hub, r: c.r + hub, hx: 0, hy: -c.r };
      }
      const total = Math.sqrt(clusters.reduce((s, c) => s + c.r * c.r, 0));
      const hub = { r: Math.max(90, total * 0.22), hub: true };
      const r = pack([hub, ...clusters], 26) + 40;
      return { name, tags: list, clusters, hub: hub.r, r, hx: 0, hy: 0 };
    });
    gs.sort((a, b) => b.tags.length - a.tags.length || byName(a.name, b.name));
    const all = Math.sqrt(gs.reduce((s, g) => s + g.r * g.r, 0));
    const root = { r: Math.max(120, all * 0.16) };
    const reach = pack([root, ...gs], Math.max(60, all * 0.03));
    const order = gs.map((g) => g.name).sort(byName);
    gs.forEach((g) => {
      g.hue = HUES[order.indexOf(g.name) % HUES.length];
      for (const c of g.clusters) {
        c.x += g.x; c.y += g.y; c.g = g;
        c.tags.forEach((t, k) => {
          t.x = c.x + c.spots[k][0]; t.y = c.y + c.spots[k][1];
          t.c = c; t.g = g;
        });
      }
    });
    const side = (f) => Math.max(root.r, ...gs.map(f));
    const l = side((g) => g.r - g.x), r = side((g) => g.r + g.x), u = side((g) => g.r - g.y), d = side((g) => g.r + g.y);
    return { groups: gs, root: root.r, r: reach + 40, x: (r - l) / 2, y: (d - u) / 2, w: r + l, h: d + u };
  }

  // The API's arrays as objects.
  function read(d) {
    const tags = d.tags.map((name, i) => {
      const parts = name.split("/");
      return { i, name, parts, group: parts[0], short: parts.slice(1).join("/"), leaf: parts.slice(parts.length > 2 ? 2 : 1).join("/"), labels: [], own: d.items ? d.items[i] : null, into: null, members: [], alike: [] };
    });
    for (const [t, m, label, at] of d.labels) tags[t].labels.push({ m, label, at });
    for (const [a, b] of d.merges) { tags[a].into = tags[b]; tags[b].members.push(tags[a]); }
    const together = new Map(d.together);
    for (const [a, b, both, share, why] of d.pairs) {
      const p = { a: tags[a], b: tags[b], both, share, why };
      tags[a].alike.push(p); tags[b].alike.push(p);
    }
    let top = 1;
    for (const t of tags) {
      t.exact = !t.members.length || together.has(t.i);
      t.items = t.own;
      if (t.own !== null && t.members.length) t.items = t.exact ? together.get(t.i) : t.members.reduce((s, m) => s + m.own, t.own);
      if (t.into === null && t.items > top) top = t.items;
      t.models = new Set([t, ...t.members].flatMap((x) => x.labels.map((l) => l.m)));
      t.find = [t.name, ...t.labels.map((l) => l.label.replace(/_/g, " "))].join("\n").toLowerCase();
    }
    for (const t of tags) t.size = 8 + 32 * (Math.log1p(t.into ? 0 : t.items || 0) / Math.log1p(top));
    return tags;
  }

  const kept = () => { try { return JSON.parse(localStorage.getItem(VIEW)) || {}; } catch { return {}; } };
  const keep = (o) => { try { localStorage.setItem(VIEW, JSON.stringify({ ...kept(), ...o })); } catch { /* private window */ } };

  // ------------------------------------------------------------------- page

  function screen(kit) {
    const { h, icon, btn, api, act, confirmDialog, errorLine, progressBlock, instanceId, when, head } = kit;

    const P = {
      data: null, map: null, tags: [], place: null,
      sel: null, picked: new Set(), picking: false, // the open tag, and tags ticked in Select mode
      filter: "all", q: "", note: null, job: null, rows: new Map(), open: new Set(),
    };
    const phone = matchMedia("(max-width:720px)"), narrow = phone.matches;
    let mode = kept().mode || (narrow ? "list" : "map");
    let canvas = null; // the map's controls, while it shows

    const root = h("div.tmap");
    const slot = h("div");
    const say = h("div.vh", { "aria-live": "polite" });

    const countText = (t) => t.items === null ? "not counted" : `${t.exact ? "" : "up to "}${num(t.items)} ${t.items === 1 ? "item" : "items"}`;
    const modelName = (m) => /^learned-\d+$/.test(P.data.models[m]) ? "Your own tag" : P.data.models[m];
    const labelName = (l) => /^learned-\d+$/.test(P.data.models[l.m]) ? "taught by example" : l.label.replace(/_/g, " ");
    const top = (t) => t.into || t; // a merged tag stands for the one it is part of

    function shown(t) {
      switch (P.filter) {
        case "all": return true;
        case "same": return t.alike.length > 0;
        case "merged": return t.members.length > 0 || t.into !== null;
        case "items": return t.items > 0;
        case "none": return t.into === null && t.items === 0;
        default: return t.models.has(Number(P.filter.slice(1)));
      }
    }

    async function load() {
      const [data, map] = await Promise.all([
        api(`tag-map?instance=${encodeURIComponent(instanceId())}`),
        api("mapping"),
      ]);
      const same = P.data && P.data.tags.length === data.tags.length && P.data.tags.every((t, i) => t === data.tags[i]);
      const was = P.sel && P.sel.name, picked = new Set([...P.picked].map((t) => t.name));
      const old = P.tags;
      P.data = data; P.map = map;
      P.tags = read(data);
      if (same) P.tags.forEach((t, i) => { t.x = old[i].x; t.y = old[i].y; t.c = old[i].c; t.g = old[i].g; });
      if (same) {
        for (const g of P.place.groups) {
          g.tags = g.tags.map((t) => P.tags[t.i]);
          for (const c of g.clusters) c.tags = c.tags.map((t) => P.tags[t.i]);
        }
      } else P.place = layout(P.tags);
      P.pairs = data.pairs.map(([a, b]) => P.tags[a].alike.find((p) => p.b === P.tags[b]));
      if (P.filter === "same" && !P.pairs.length) P.filter = "all";
      P.bySize = [...P.tags].sort((a, b) => b.size - a.size);
      P.sel = P.tags.find((t) => t.name === was) || null;
      if (P.sel) P.sel = top(P.sel);
      P.picked = new Set(P.tags.filter((t) => picked.has(t.name) && !t.into));
      if (P.filter.startsWith("m") && P.filter !== "merged" && Number(P.filter.slice(1)) >= data.models.length) P.filter = "all";
    }

    // -- merging ----------------------------------------------------------

    async function save(changes, done) {
      const r = await api("mapping", { base: P.data.version, changes });
      P.note = { text: done, save: r.save };
      await load();
      paint();
    }

    // Everything that merges ends here: pick the name to keep, see what the
    // server says it touches, then save.
    async function merge(list, into) {
      const tags = [...new Set(list.map(top))];
      if (tags.length < 2) return;
      tags.sort((a, b) => (b.items || 0) - (a.items || 0) || byName(a.name, b.name));
      let to = into ? top(into) : tags[0];
      const changes = () => [{ op: "merge", tags: tags.filter((t) => t !== to).map((t) => t.name), into: to.name }];
      const info = h("div.tm-info", { role: "status" });
      let turn = 0;
      const look = async () => {
        const mine = ++turn;
        fill(info, h("p.note", "Checking your rules\u2026"));
        try {
          const r = await api("mapping/check", { base: P.data.version, changes: changes() });
          if (mine !== turn) return;
          fill(info, ...(r.ok ? effects(r.summary) : [h("p.note.warn", problem(r.problems))]));
        } catch (e) {
          if (mine === turn) fill(info, errorLine(e));
        }
      };
      const pick = h("fieldset.tm-keep", h("legend", "Keep the name"),
        tags.slice(0, 200).map((t) => {
          const box = h("input", { type: "radio", name: "tm-keep", checked: t === to, onchange: () => { to = t; look(); } });
          return h("label", box, h("span", h("b", t.short), h("span.note", ` ${t.group}, ${countText(t)}`)));
        }));
      look();
      const yes = await confirmDialog({
        title: tags.length === 2 ? "Merge these two tags?" : `Merge ${num(tags.length)} tags?`,
        body: ["Every model label keeps working and keeps its own cutoff. They all write one tag from now on. You can split them again at any time."],
        extra: h("div", pick, info),
        ok: "Merge",
      });
      if (!yes) return;
      await act(h("button"), slot, async () => {
        P.picked.clear(); P.picking = false;
        P.sel = to;
        await save(changes(), `Merged into ${to.short}.`);
        if (canvas) canvas.show(P.sel, false);
      });
    }

    function effects(s) {
      const out = [];
      if (s.rules) out.push(h("p.note", `${num(s.rules)} of your rules ${s.rules === 1 ? "names" : "name"} one of these tags and will follow the merge.`));
      if (s.rules_leaving_out_more) out.push(h("p.note.warn", `${num(s.rules_leaving_out_more)} of them ${s.rules_leaving_out_more === 1 ? "leaves" : "leave"} items out by one of these tags, so ${s.rules_leaving_out_more === 1 ? "it" : "they"} may leave out more.`));
      if (s.trash_rules) out.push(h("p.note.warn", `${num(s.trash_rules)} ${s.trash_rules === 1 ? "is a trash rule. It waits" : "are trash rules. They wait"} until you say here that ${s.trash_rules === 1 ? "it is" : "they are"} still right.`));
      if (!out.length) out.push(h("p.note", "None of your rules use these tags."));
      return out;
    }

    const PROBLEMS = {
      tag_group_unknown: "One of these tags uses a group that isn't in your tag mapping any more.",
      name_refused: "Siftar doesn't work with one of these names.",
      same_tag: "A tag can't be merged into itself.",
      already_merged: "One of these is part of another tag already. Split it first.",
      not_merged: "That tag isn't merged any more.",
      too_many: "That is more merges than Siftar can keep.",
    };
    const problem = (list) => PROBLEMS[list[0] && list[0].code] || "Siftar can't make this change.";

    async function split(t, whole) {
      const from = t.into || t;
      const yes = await confirmDialog({
        title: whole ? `Split ${from.short} again?` : `Take ${t.short} out?`,
        body: [whole ? `The ${num(from.members.length)} merged ${from.members.length === 1 ? "tag gets its" : "tags get their"} own name back.` : `${t.short} becomes a tag of its own again.`,
          "Photos change only when you write a tag run for real."],
        ok: whole ? "Split" : "Take out",
      });
      if (yes) await act(h("button"), slot, () => save([{ op: "split", tag: t.name }], whole ? `Split ${from.short} again.` : `Took ${t.short} out of ${from.short}.`));
    }

    // Find another tag by name: for tags too far apart to drag.
    function mergeWith(t) {
      const list = h("div.tm-hits", { role: "listbox", "aria-label": "Tags" });
      const input = h("input.in", { type: "search", placeholder: "Type a tag or label", "aria-label": "Find the other tag", autocomplete: "off", spellcheck: "false" });
      const d = h("dialog.wide", { "aria-labelledby": "tm-w" });
      const close = () => { d.close(); d.remove(); };
      const go = (x) => { close(); merge([t, x], (x.items || 0) >= (t.items || 0) ? x : t); };
      const find = () => {
        const hits = search(input.value, 30).filter((x) => top(x) !== t);
        fill(list, ...hits.map((x) => h("button.tm-hit", { type: "button", role: "option", onclick: () => go(top(x)) }, hitLine(x, input.value))));
        if (!hits.length) fill(list, h("p.note", input.value.trim() ? "No tag or label like that." : "Start typing to find the other tag."));
      };
      input.addEventListener("input", find);
      input.addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); list.querySelector("button")?.click(); } });
      d.append(h("h2", { id: "tm-w" }, `Merge ${t.short} with\u2026`), input, list, h("div.end", btn("Cancel", { kind: "g", onclick: close })));
      d.addEventListener("cancel", (e) => { e.preventDefault(); close(); });
      document.body.appendChild(d);
      d.showModal();
      find();
      input.focus();
    }

    // -- search -----------------------------------------------------------

    function search(text, most) {
      const q = text.trim().toLowerCase().replace(/_/g, " ");
      if (!q) return [];
      const rank = (t) => {
        const s = t.short.toLowerCase();
        if (s === q) return 0;
        if (s.startsWith(q)) return 1;
        if (t.name.toLowerCase().includes(q)) return 2;
        return t.find.includes(q) ? 3 : 9;
      };
      return P.tags.map((t) => [rank(t), t]).filter((x) => x[0] < 9)
        .sort((a, b) => a[0] - b[0] || (b[1].items || 0) - (a[1].items || 0) || byName(a[1].name, b[1].name))
        .slice(0, most).map((x) => x[1]);
    }

    function hitLine(t, text) {
      const q = text.trim().toLowerCase().replace(/_/g, " ");
      const l = t.name.toLowerCase().includes(q) ? null : t.labels.find((x) => x.label.replace(/_/g, " ").toLowerCase().includes(q));
      const sub = [t.group, t.into ? `part of ${t.into.short}` : countText(t), l ? `label \u201c${labelName(l)}\u201d` : null].filter(Boolean).join(", ");
      return [h("b", t.short), h("span.note", sub)];
    }

    function searchBox() {
      const list = h("div.tm-drop", { hidden: true, role: "listbox", "aria-label": "Tags found" });
      const input = h("input", { type: "search", id: "tm-q", placeholder: "Find a tag or label", "aria-label": "Find a tag or label", autocomplete: "off", spellcheck: "false" });
      input.value = P.q;
      const go = (t) => { list.hidden = true; if (mode === "map") { open(top(t)); canvas.show(t, true); } else open(top(t)); };
      const find = () => {
        P.q = input.value;
        if (mode === "list") { P.rows.clear(); paintBody(); return; }
        const hits = search(P.q, 50);
        fill(list, ...(hits.length ? hits.map((t) => h("button.tm-hit", { type: "button", role: "option", onclick: () => go(t) }, hitLine(t, P.q))) : [h("p.note", "No tag or label like that.")]));
        list.hidden = !P.q.trim();
      };
      input.addEventListener("input", find);
      input.addEventListener("focus", () => { if (mode === "map" && P.q.trim()) find(); });
      const box = h("div.search.tm-search", icon("search"), input, list);
      box.addEventListener("keydown", (e) => {
        const all = [...list.querySelectorAll("button")], at = all.indexOf(document.activeElement);
        if (e.key === "Escape") { list.hidden = true; input.focus(); }
        else if (e.key === "Enter" && e.target === input && mode === "map") { e.preventDefault(); all[0]?.click(); }
        else if (e.key === "ArrowDown" && !list.hidden) { e.preventDefault(); all[Math.min(all.length - 1, at + 1)]?.focus(); }
        else if (e.key === "ArrowUp" && !list.hidden) { e.preventDefault(); (at > 0 ? all[at - 1] : input).focus(); }
      });
      box.addEventListener("focusout", (e) => { if (!box.contains(e.relatedTarget)) list.hidden = true; });
      return box;
    }

    // -- tags that look the same: suggestions, each one yours to decide ------

    const alikeOf = (t) => [t, ...t.members].flatMap((x) => x.alike);

    function pairRow(p, from) {
      const a = from && top(p.b) === from ? p.b : p.a, b = a === p.a ? p.b : p.a;
      const smaller = Math.round(p.share * 100);
      const why = p.why === "name"
        ? `Nearly the same words, and ${smaller}% of the smaller tag's items have both.`
        : `Different models, nearly always on the same items: ${num(p.both)} have both.`;
      const no = btn("Not the same", { kind: "g" });
      no.addEventListener("click", () => act(no, slot, async () => {
        const tags = [p.a.name, p.b.name];
        await api("tag-map/apart", { tags });
        P.note = { text: `Siftar won't suggest ${p.a.short} and ${p.b.short} again.`, apart: tags };
        await load();
        paint();
      }));
      return h("div.tm-pair",
        from ? h("p", "Looks the same as ", h("b", b.short), b.group === a.group ? "" : ` (${b.group})`)
          : h("p", h("b", a.short), " and ", h("b", b.short), a.group === b.group ? h("span.note", ` ${a.group}`) : h("span.note", ` ${a.group}, ${b.group}`)),
        h("p.note", why),
        h("div.tm-acts", btn("Merge\u2026", { onclick: () => merge([p.a, p.b]) }), no,
          !from && canvas ? btn("Show", { kind: "g", onclick: () => { canvas.show(top(p.a), true); } }) : null));
    }

    let most = 20;
    function pairList() {
      const left = P.pairs.length - most;
      fill(panel, h("div.tm-top", h("div", h("h2", "Tags that look the same"),
        h("p.note", "Only suggestions, from the last count. Nothing is merged unless you say so."))),
      P.pairs.slice(0, most).map((p) => pairRow(p, null)),
      left > 0 ? btn(`Show ${num(Math.min(20, left))} more`, { kind: "g", onclick: () => { most += 20; const at = panel.scrollTop; pairList(); panel.scrollTop = at; } }) : null);
    }

    // -- the open tag -----------------------------------------------------

    function open(t) {
      P.sel = t;
      paintPanel();
      if (canvas) canvas.draw();
      // On a phone the panel covers the lower part: bring the map above it.
      if (t && canvas && phone.matches) canvas.el.scrollIntoView({ block: "start" });
      if (t) say.textContent = `${t.short}, ${t.group}, ${countText(t)}`;
    }

    const panel = h("aside.card.tm-panel", { "aria-label": "Chosen tag", tabindex: "-1" });

    function paintPanel() {
      const t = P.sel;
      panel.hidden = !t && P.filter !== "same";
      if (panel.hidden) return;
      if (!t) { pairList(); return; }
      const labels = (x) => x.labels.map((l) => h("li", h("span", labelName(l)), h("span.note", `${modelName(l.m)}, when at least ${Math.round(l.at * 100)}% sure`)));
      const few = (x) => {
        const all = labels(x);
        const ul = h("ul.tm-labels", all.slice(0, 12));
        if (all.length > 12) {
          const more = btn(`Show all ${num(all.length)}`, { kind: "g", onclick: () => { ul.append(...all.slice(12)); more.remove(); } });
          return [ul, more];
        }
        return ul;
      };
      fill(panel, h("div.tm-top", h("div", h("h2", t.short), h("p.note", `${t.group}, ${countText(t)}`)),
          h("button.icon-btn", { type: "button", "aria-label": "Close", onclick: () => { open(null); if (canvas) canvas.focus(); } }, icon("x"))),
        h("div.tm-acts",
          btn("Merge with\u2026", { icon: "plus", onclick: () => mergeWith(t) }),
          t.members.length ? btn("Split all", { kind: "g", onclick: () => split(t, true) }) : null,
          canvas ? btn("Show on map", { kind: "g", onclick: () => canvas.show(t, true) }) : null),
        alikeOf(t).map((p) => pairRow(p, t)),
        h("h3", t.members.length ? "Its own labels" : "Labels behind it"),
        t.labels.length ? few(t) : h("p.note", "None. Only merged tags feed it."),
        t.members.map((m) => h("div.tm-part",
          h("div.tm-top", h("div", h("b", m.short), h("p.note", `${m.group === t.group ? "" : `${m.group}, `}${m.own === null ? "not counted" : `${num(m.own)} ${m.own === 1 ? "item" : "items"}`}`)),
            btn("Take out", { kind: "g", onclick: () => split(m, false) })), few(m))));
      panel.scrollTop = 0;
    }

    // -- the list ---------------------------------------------------------

    function listView() {
      const q = P.q.trim().toLowerCase().replace(/_/g, " ");
      const out = [];
      for (const g of P.place.groups.slice().sort((a, b) => byName(a.name, b.name))) {
        const list = g.tags.filter((t) => shown(t) && (!q || t.find.includes(q)));
        if (!list.length) continue;
        const isOpen = !!q || P.open.has(g.name);
        const body = h("div.tm-rows");
        const more = () => {
          const n = P.rows.get(g.name) || ROWS;
          fill(body, ...list.slice(0, n).map(row));
          if (list.length > n) body.append(btn(`Show ${num(Math.min(ROWS, list.length - n))} more of ${num(list.length - n)}`, { kind: "g", onclick: () => { P.rows.set(g.name, n + ROWS); more(); body.children[n]?.querySelector("button")?.focus(); } }));
        };
        if (isOpen) more();
        const d = h("details.card.tm-group", { open: isOpen }, h("summary", h("b", g.name), h("span.note", `${num(list.length)} ${list.length === 1 ? "tag" : "tags"}`)), body);
        d.addEventListener("toggle", () => {
          if (d.open) { P.open.add(g.name); if (!body.childNodes.length) more(); } else if (!q) P.open.delete(g.name);
        });
        out.push(d);
      }
      if (!out.length) out.push(h("p.say", "No tags match."));
      return h("div.tm-list", out);
    }

    function row(t) {
      const box = P.picking ? h("input", { type: "checkbox", checked: P.picked.has(top(t)), "aria-label": `Pick ${t.short}`, disabled: !!t.into, onchange: () => { toggle(t); } }) : null;
      const sub = t.into ? `part of ${t.into.short}` : [countText(t), t.members.length ? `${num(t.members.length)} merged in` : null, `${num(t.labels.length)} ${t.labels.length === 1 ? "label" : "labels"}`].filter(Boolean).join(", ");
      return h("div.tm-row", box, h("button.tm-hit", { type: "button", onclick: () => { open(top(t)); } }, h("b", t.short), h("span.note", sub)));
    }

    function toggle(t) {
      const x = top(t);
      if (!P.picked.delete(x)) P.picked.add(x);
      paintBar();
      if (canvas) canvas.draw();
    }

    // -- bars -------------------------------------------------------------

    const bar = h("div.tm-bar");
    function paintBar() {
      const out = [];
      if (P.picking) {
        const n = P.picked.size;
        out.push(h("div.card.mini.gate", { role: "status" },
          h("span", n ? `${num(n)} ${n === 1 ? "tag" : "tags"} picked` : mode === "map" ? "Click tags to pick them, or drag a box around them." : "Tick the tags that mean the same."),
          btn("Merge them", { disabled: n < 2, onclick: () => merge([...P.picked]) }),
          btn("Done", { kind: "g", onclick: () => { P.picking = false; P.picked.clear(); paint(); } })));
      }
      if (P.note) {
        const undo = P.note.save || P.note.apart ? btn("Undo", { kind: "g", icon: "undo" }) : null;
        if (undo) undo.addEventListener("click", () => act(undo, slot, async () => {
          if (P.note.apart) await api("tag-map/apart", { tags: P.note.apart, apart: false });
          else await api(`mapping/saves/${P.note.save}/undo`, {});
          P.note = { text: "Undone.", quiet: !!P.note.apart };
          await load();
          paint();
        }));
        const dry = btn("Start a tag dry run", { icon: "flask" });
        dry.addEventListener("click", () => act(dry, slot, async () => {
          const j = await api("jobs", { kind: "tag", instance: instanceId() });
          location.hash = `#/plan/${j.job}`;
        }));
        out.push(h("div.card.mini.gate", { role: "status" }, h("span", h("b", P.note.text), P.note.apart || P.note.quiet ? "" : " Photos don't change until you look at a dry run and write it."), undo, P.note.apart || P.note.quiet ? null : dry));
      }
      fill(bar, ...out);
    }

    // Trash rules that name a merged tag do nothing until said right again.
    const trash = h("div");
    async function paintTrash() {
      const waiting = P.map.trash_rules_waiting, runs = P.map.trash_rules_waiting_for_tag_run;
      if (!waiting.length && !runs.length) { fill(trash); return; }
      let names = [];
      try { names = (await api("rules")).rules.map((r) => r.title); } catch { /* numbers do */ }
      const name = (i) => names[i] || `Rule ${i + 1}`;
      fill(trash, h("section.card",
        h("h2", "Trash rules on hold"),
        waiting.map((w) => {
          const ok = btn("It's still right", { kind: "o" });
          ok.addEventListener("click", async () => {
            const yes = await confirmDialog({ title: `Let \u201c${name(w.rule)}\u201d work again?`, body: ["This rule moves items to the trash, and it names a merged tag, so it may match more items than before. Its next dry run shows how many."], ok: "It's still right", danger: true });
            if (yes) await act(ok, slot, async () => { await api("mapping/trash-ok", { rule: w.rule, fingerprint: w.fingerprint }); await load(); paint(); });
          });
          return h("div.gate", h("span", h("b", name(w.rule)), " names a merged tag, so it moves nothing for now."), ok);
        }),
        runs.map((w) => h("p.note", `${name(w.rule)} waits for a finished tag run on ${w.instance}, because photos there still carry a tag that was split.`))));
    }

    // -- counting ---------------------------------------------------------

    const status = h("div");
    let polling = false;
    async function poll() {
      if (polling) return;
      polling = true;
      try {
        for (;;) {
          const was = P.job;
          const list = (await api("jobs")).jobs;
          P.job = list.find((j) => j.kind === "tag_map" && j.instance === instanceId() && ["pending", "running"].includes(j.state)) || null;
          if (was && !P.job) { await load(); if (root.isConnected) paint(); }
          paintStatus();
          if (!P.job) return;
          await new Promise((r) => setTimeout(r, 2000));
          if (!root.isConnected) return;
        }
      } catch { /* the page's own refresh says when Siftar can't be reached */ } finally { polling = false; }
    }

    function paintStatus() {
      const c = P.data.counted, live = P.tags.filter((t) => !t.into).length;
      const merged = P.tags.length - live;
      const line = `${num(live)} ${live === 1 ? "tag" : "tags"} from ${num(P.data.models.length)} ${P.data.models.length === 1 ? "model" : "models"}${merged ? `, ${num(merged)} merged into another` : ""}. `;
      if (P.job) { fill(status, h("p.note", line, "Counting the items on each tag."), progressBlock(P.job) || h("p.note", "Queued: starts when Siftar's worker is free.")); return; }
      const go = btn(c ? "Count again" : "Count items", { kind: c && c.current ? "g" : "o", icon: "refresh" });
      go.addEventListener("click", () => act(go, slot, async () => { await api("jobs", { kind: "tag_map", instance: instanceId() }); await poll(); }));
      fill(status, h("div.gate", h("p.note", line, !c ? `Not counted yet on ${instanceId()}: a count shows how many items each tag is on.`
        : c.current ? `Counted ${when(c.at)} on ${instanceId()}.` : `Counted ${when(c.at)} on ${instanceId()}, before the tags or models last changed.`), go));
    }

    // -- putting it together ------------------------------------------------

    const body = h("div.tm-body"), tools = h("div.tm-tools");

    function paintTools() {
      const seg = (m, name, ic) => h("button.btn.g", { type: "button", "aria-pressed": String(mode === m), onclick: () => { mode = m; keep({ mode }); paint(); } }, icon(ic), name);
      const pick = h("select.in", { "aria-label": "Show", onchange: (e) => { P.filter = e.target.value; P.rows.clear(); if (P.filter === "same") P.sel = null; paintPanel(); if (canvas) canvas.draw(); else paintBody(); } },
        [["all", "All tags"], ["same", `Look the same (${num(P.pairs.length)})`], ["merged", "Merged tags"], ["items", "Tags with items"], ["none", "Tags with no items"]].map(([v, n]) => h("option", { value: v, selected: P.filter === v, disabled: v === "same" ? !P.pairs.length : (v === "none" || v === "items") && !P.data.counted }, n)),
        P.data.models.map((_, i) => h("option", { value: `m${i}`, selected: P.filter === `m${i}` }, `From ${modelName(i)}`)));
      fill(tools, searchBox(), pick,
        btn("Select", { kind: "g", icon: "check", onclick: () => { P.picking = !P.picking; P.picked.clear(); paint(); } }),
        h("div.tm-seg", { role: "group", "aria-label": "View" }, seg("map", "Map", "spark"), seg("list", "List", "list")));
      tools.children[2].setAttribute("aria-pressed", String(P.picking));
    }

    function paintBody() {
      if (mode === "map") {
        if (!canvas) { canvas = mapView(P, { h, icon, btn, open, merge, toggle, shown, countText, labelName, modelName, top, picked: () => paintBar() }); }
        if (!canvas.el.isConnected) fill(body, canvas.el);
        canvas.draw();
      } else {
        if (canvas) { canvas.stop(); canvas = null; }
        fill(body, listView());
      }
    }

    function paint() {
      paintTools(); paintStatus(); paintBar(); paintTrash(); paintBody(); paintPanel();
    }

    return (async () => {
      const title = head("Tag map");
      await load();
      if (!P.data.mapping) return [title, h("p.say", "There is no tag mapping yet. Siftar's settings file says where it goes; the tags in it show up here.")];
      if (!P.tags.length) return [title, h("p.say", P.data.indexed_at ? "Your tag mapping has no tags yet." : "Siftar's worker is still preparing the map. It takes about a minute after an update. Then open this page again.")];
      root.append(tools, status, bar, slot, h("div.tm-main", body, panel), trash, say);
      paint();
      poll();
      return [title, h("p.say", "Every tag your models can give, and the model labels behind each one. If two tags mean the same, drag one onto the other, or open one and press Merge with\u2026"), root];
    })();
  }

  // -------------------------------------------------------------- the canvas

  function mapView(P, k) {
    const { h, icon } = k;
    const cv = h("canvas.tm-canvas", { tabindex: "0", role: "application", "aria-label": "Tag map. Arrow keys move between tags, plus and minus zoom, Enter opens a tag, M merges it. The List view has the same tags as text." });
    const mini = h("canvas.tm-mini", { "aria-hidden": "true" });
    const crumbs = h("nav.tm-crumbs", { "aria-label": "Where you are" });
    const zoomBtn = (name, label, fn) => h("button.icon-btn", { type: "button", "aria-label": label, title: label, onclick: fn }, name === "minus" ? h("b", "\u2212") : icon(name));
    const el = h("div.tm-map", cv, crumbs, mini,
      h("div.tm-zoom", zoomBtn("plus", "Zoom in", () => zoomBy(1.6)), zoomBtn("minus", "Zoom out", () => zoomBy(1 / 1.6)), zoomBtn("home", "Whole map", () => whole(true))));
    const c = cv.getContext("2d"), mc = mini.getContext("2d");
    const calm = matchMedia("(prefers-reduced-motion:reduce)");
    let W = 0, H = 0, dpr = 1, frame = 0, colours = null;
    let V = null;        // {x, y, k}: the map point in the middle, and the zoom
    let hover = null, drag = null, box = null, fly = null, crumbKey = "", saveT = 0;
    const widths = new Map();

    // -- colours follow the page's theme ----------------------------------
    function palette() {
      const s = getComputedStyle(document.documentElement);
      const v = (n) => s.getPropertyValue(n).trim();
      const dark = document.documentElement.classList.contains("dark");
      return { dark, bg: v("--bg"), ink: v("--ink"), muted: v("--muted"), line: v("--line"), pr: v("--pr"), warn: v("--warn"), ps: v("--ps"), gray: v("--gray"),
        g: (hue, a = 1) => `hsl(${hue} ${dark ? 42 : 48}% ${dark ? 66 : 36}% / ${a})` };
    }
    const themed = new MutationObserver(() => { colours = null; draw(); });
    themed.observe(document.documentElement, { attributes: true, attributeFilter: ["class"] });
    const sized = new ResizeObserver(() => {
      const r = el.getBoundingClientRect();
      if (!r.width || !r.height) return;
      const first = !W;
      W = r.width; H = r.height; dpr = Math.min(2, window.devicePixelRatio || 1);
      cv.width = Math.round(W * dpr); cv.height = Math.round(H * dpr);
      mini.width = Math.round(132 * dpr); mini.height = Math.round(132 * dpr);
      if (first) start();
      now();
    });
    sized.observe(el);
    document.fonts?.ready.then(() => { widths.clear(); draw(); });

    function stop() { themed.disconnect(); sized.disconnect(); cancelAnimationFrame(frame); clearTimeout(saveT); frame = 0; }

    const fit = () => Math.min(W / P.place.w, H / P.place.h) * 0.94;
    const least = () => fit() * 0.8;
    const sx = (x) => (x - V.x) * V.k + W / 2, sy = (y) => (y - V.y) * V.k + H / 2;
    const wx = (x) => (x - W / 2) / V.k + V.x, wy = (y) => (y - H / 2) / V.k + V.y;

    function start() {
      const s = kept().at;
      if (s && [s.x, s.y, s.k].every(Number.isFinite) && Math.hypot(s.x, s.y) < P.place.r) V = { x: s.x, y: s.y, k: clamp(s.k, least(), MAX_ZOOM) };
      else whole(false);
    }

    function bound() {
      V.k = clamp(V.k, least(), MAX_ZOOM);
      const d = Math.hypot(V.x, V.y);
      if (d > P.place.r) { V.x *= P.place.r / d; V.y *= P.place.r / d; }
    }

    function moved() {
      bound(); draw();
      clearTimeout(saveT);
      saveT = setTimeout(() => keep({ at: { x: Math.round(V.x), y: Math.round(V.y), k: V.k } }), 400);
    }

    function zoomAt(px, py, f) {
      const x = wx(px), y = wy(py);
      V.k = clamp(V.k * f, least(), MAX_ZOOM);
      V.x = x - (px - W / 2) / V.k; V.y = y - (py - H / 2) / V.k;
      moved();
    }
    function zoomBy(f) { go({ x: V.x, y: V.y, k: clamp(V.k * f, least(), MAX_ZOOM) }, 180); }
    function whole(slow) { go({ x: P.place.x, y: P.place.y, k: fit() }, slow ? 450 : 0); }
    function around(o, slow = true) { go({ x: o.x, y: o.y, k: clamp((Math.min(W, H) * 0.94) / (2 * o.r), least(), 1.1) }, slow ? 450 : 0); }

    // Fly there. A far trip zooms out on the way, so you see where you go.
    function go(to, ms) {
      if (!V || !ms || calm.matches) { V = { ...to }; fly = null; moved(); return; }
      const far = Math.hypot(to.x - V.x, to.y - V.y);
      const mid = Math.min(V.k, to.k, Math.max(least(), (Math.min(W, H) * 0.7) / Math.max(1, far)));
      fly = { from: { ...V }, to, t0: performance.now(), ms: ms + (mid < Math.min(V.k, to.k) ? 350 : 0), dip: Math.log(Math.min(V.k, to.k) / mid) };
      draw();
    }
    function step(t) {
      const u = clamp((t - fly.t0) / fly.ms, 0, 1), e = u * u * (3 - 2 * u);
      const { from, to } = fly;
      V.k = Math.exp(Math.log(from.k) + (Math.log(to.k) - Math.log(from.k)) * e - fly.dip * Math.sin(Math.PI * e));
      V.x = from.x + (to.x - from.x) * e; V.y = from.y + (to.y - from.y) * e;
      if (u >= 1) { V = { ...to }; fly = null; moved(); }
    }

    function show(t, near) {
      if (!V) return;
      if (near || V.k < PILLS || !inView(t)) go({ x: t.x, y: t.y, k: Math.max(V.k, 0.95) }, 500);
      else draw();
    }
    const inView = (t) => { const x = sx(t.x), y = sy(t.y); return x > 60 && x < W - 60 && y > 40 && y < H - 40; };

    // -- drawing ------------------------------------------------------------
    function draw() { if (!frame) frame = requestAnimationFrame((t) => { frame = 0; if (!el.isConnected) return; if (fly) step(t); if (drag?.pan) edge(); paint(); if (fly || drag?.pan) draw(); }); }
    function now() { if (V) paint(); }

    function width(text, font) {
      const key = `${font}|${text}`;
      let w = widths.get(key);
      if (w === undefined) {
        if (widths.size > 40000) widths.clear();
        c.font = font; w = c.measureText(text).width; widths.set(key, w);
      }
      return w;
    }
    function cut(text, font, most) {
      if (width(text, font) <= most) return text;
      const key = `${font}|${most}|${text}`;
      let s = widths.get(key);
      if (s === undefined) {
        let a = 1, b = text.length;
        while (a < b) { const m = (a + b + 1) >> 1; if (width(`${text.slice(0, m)}\u2026`, font) <= most) a = m; else b = m - 1; }
        s = `${text.slice(0, a)}\u2026`;
        widths.set(key, s);
      }
      return s;
    }
    const face = (px, w = 500) => `${w} ${px}px Overpass, system-ui, sans-serif`;
    function round(x, y, w, hh, r) { c.beginPath(); c.roundRect(x, y, w, hh, r); }

    // Names never overlap: each one takes its spot on a coarse grid.
    let taken = null, gridW = 0;
    function room(x, y, w, hh) {
      const a = Math.floor(x / 8), b = Math.floor((x + w) / 8), t = Math.floor(y / 7), u = Math.floor((y + hh) / 7);
      if (a < 0 || t < 0 || b >= gridW || (u + 1) * gridW > taken.length) return false;
      for (let i = t; i <= u; i++) for (let j = a; j <= b; j++) if (taken[i * gridW + j]) return false;
      for (let i = t; i <= u; i++) for (let j = a; j <= b; j++) taken[i * gridW + j] = 1;
      return true;
    }
    function halo(text, x, y, colour) { c.lineWidth = 3; c.strokeStyle = colours.bg; c.strokeText(text, x, y); c.fillStyle = colour; c.fillText(text, x, y); }

    function paint() {
      if (!W || !V) return;
      colours = colours || palette();
      const C = colours, K = V.k;
      gridW = Math.ceil(W / 8) + 1;
      taken = new Uint8Array(gridW * (Math.ceil(H / 7) + 1));
      c.setTransform(dpr, 0, 0, dpr, 0, 0);
      c.clearRect(0, 0, W, H);
      c.textBaseline = "middle"; c.lineJoin = "round";
      const seen = (o, r) => { const x = sx(o.x), y = sy(o.y), q = r * K; return x + q > 0 && x - q < W && y + q > 0 && y - q < H; };
      const groups = P.place.groups.filter((g) => seen(g, g.r));

      // From the middle to each group, then each group to its parts.
      c.textAlign = "center";
      const X0 = sx(0), Y0 = sy(0);
      c.strokeStyle = C.line; c.lineWidth = clamp(P.place.root * K * 0.05, 1, 5);
      c.beginPath();
      for (const g of P.place.groups) { c.moveTo(X0, Y0); c.lineTo(sx(g.x), sy(g.y)); }
      c.stroke();
      const rr = P.place.root * K;
      c.beginPath(); c.arc(X0, Y0, rr, 0, 7); c.fillStyle = C.pr; c.fill();
      if (rr > 26) { c.fillStyle = C.bg; c.font = face(clamp(rr * 0.26, 11, 44), 700); c.fillText("Your tags", X0, Y0); }
      room(X0 - rr, Y0 - rr, 2 * rr, 2 * rr);

      const pills = K >= PILLS;
      const near = [];
      const links = P.sel ? [P.sel, ...P.sel.members].flatMap((t) => t.alike) : P.filter === "same" ? P.pairs : [];
      for (const g of groups) {
        const x = sx(g.x), y = sy(g.y), r = g.r * K;
        c.beginPath(); c.arc(x, y, r, 0, 7);
        c.fillStyle = C.bg; c.fill();
        c.fillStyle = C.g(g.hue, C.dark ? 0.1 : 0.07); c.fill();
        const cl = g.clusters.filter((q) => seen(q, q.r));
        if (r > 50) {
          c.strokeStyle = C.g(g.hue, 0.28); c.lineWidth = clamp(3 * K, 0.6, 3);
          c.beginPath();
          if (cl.length > 1) for (const q of cl) { c.moveTo(x, y); c.lineTo(sx(q.x), sy(q.y)); }
          c.stroke();
          c.fillStyle = C.bg;
          c.beginPath();
          for (const q of cl) { const qx = sx(q.x), qy = sy(q.y), qr = q.r * K; c.moveTo(qx + qr, qy); c.arc(qx, qy, qr, 0, 7); }
          c.fill();
          c.strokeStyle = C.g(g.hue, 0.22); c.lineWidth = 1; c.stroke();
        }
        const hr = g.hub * K;
        if (!g.hy) { c.beginPath(); c.arc(x, y, hr, 0, 7); c.fillStyle = C.g(g.hue); c.fill(); }
        g.view = cl;
        if (pills) { for (const q of cl) near.push(...q.tags); continue; }
        dots(g, cl);
      }

      // Group names first, then parts, then tags by size: the big ones win.
      for (const g of groups) {
        const hr = g.hub * K, x = sx(g.x + g.hx), y = sy(g.y + g.hy);
        if (g.hy) {
          // The name sits in a small tab on the rim.
          const px = clamp(hr * 0.5, 13, 34), f = face(px, 700), w = width(g.name, f) + px * 1.4, tall = px * 1.7;
          if (g.r * K < 16 || !room(x - w / 2, y - tall / 2, w, tall)) continue;
          c.beginPath(); c.roundRect(x - w / 2, y - tall / 2, w, tall, tall / 2); c.fillStyle = C.g(g.hue); c.fill();
          c.font = f; c.fillStyle = C.bg; c.fillText(g.name, x, y);
          continue;
        }
        const px = clamp(hr * 0.42, 12, 40), f = face(px, 700), w = width(g.name, f);
        if (g.r * K < 16) continue;
        const inside = w < hr * 1.8;
        if (!room(x - w / 2, y - px / 2, w, px)) continue;
        c.font = f;
        if (inside) { c.fillStyle = C.bg; c.fillText(g.name, x, y); if (hr > 44) { c.font = face(px * 0.5); c.fillText(`${num(g.tags.length)} tags`, x, y + px * 0.85); } }
        else halo(g.name, x, y, C.ink);
      }
      const partF = face(12, 700);
      for (const g of groups) for (const q of g.view) {
        if (!q.name || q.r * K < 34) continue;
        const w = width(q.name, partF), x = sx(q.x), y = sy(q.y) - q.r * K + 2;
        if (w > q.r * K * 2 || !room(x - w / 2, y - 7, w, 14)) continue;
        c.font = partF; halo(q.name, x, y, C.g(g.hue));
      }
      if (pills) for (const t of near) pill(t, t === hover);
      else names();

      // Dashed lines between tags that look the same.
      if (links.length) {
        const off = pills ? (CW / 2 - PW / 2 - 6) * K : 0;
        c.setLineDash([6, 5]); c.strokeStyle = C.warn; c.lineWidth = 2;
        c.beginPath();
        for (const p of links) {
          const a = k.top(p.a), b = k.top(p.b), y1 = sy(a.y) + (pills ? PH / 2 : 0) * K, y2 = sy(b.y) + (pills ? PH / 2 : 0) * K, x1 = sx(a.x) - off, x2 = sx(b.x) - off;
          c.moveTo(x1, y1); c.quadraticCurveTo((x1 + x2) / 2, Math.max(y1, y2) + Math.min(60, Math.abs(x1 - x2) * 0.2), x2, y2);
        }
        c.stroke(); c.setLineDash([]);
      }

      if (drag?.tag) {
        const t = drag.tag;
        c.globalAlpha = 0.92; pillAt(t, drag.x, drag.y, Math.max(K, 0.9), true, true); c.globalAlpha = 1;
        if (drag.over) { const s = Math.max(K, PILLS); c.strokeStyle = C.pr; c.lineWidth = 3; round(sx(drag.over.x) - (CW / 2) * s, sy(drag.over.y) - (PH / 2 + 5) * s, (PW + 10) * s, (PH + 10) * s, 20 * s); c.stroke(); }
      }
      if (box) { c.fillStyle = C.g(168, 0.12); c.strokeStyle = C.pr; c.lineWidth = 1.5; const { a, b } = box; c.beginPath(); c.rect(Math.min(a.x, b.x), Math.min(a.y, b.y), Math.abs(a.x - b.x), Math.abs(a.y - b.y)); c.fill(); c.stroke(); }
      overview();
      where();
    }

    const mark = (t) => t === P.sel || P.picked.has(t);
    const dot = (t) => clamp(t.size * V.k, t.into ? 0.8 : 1.2, 11);

    function dots(g, cl) {
      const C = colours, on = [], off = [];
      for (const q of cl) for (const t of q.tags) (k.shown(t) ? on : off).push(t);
      const all = (list, a) => {
        c.fillStyle = C.g(g.hue, a);
        c.beginPath();
        for (const t of list) {
          if (t.into && a === 1) continue;
          const x = sx(t.x), y = sy(t.y), r = dot(t);
          if (x < -12 || y < -12 || x > W + 12 || y > H + 12) continue;
          if (r < 2.2) c.rect(x - r, y - r, 2 * r, 2 * r);
          else { c.moveTo(x + r, y); c.arc(x, y, r, 0, 7); }
        }
        c.fill();
      };
      all(off, 0.16); all(on, 1);
      const joined = on.filter((t) => t.into);
      if (joined.length) all(joined, 0.35);
    }

    function names() {
      const C = colours, f = face(12), bold = face(12, 700);
      let n = 0;
      const one = (t, must) => {
        const x = sx(t.x), y = sy(t.y);
        if (x < 0 || y < 0 || x > W || y > H) return;
        const r = dot(t), font = must ? bold : f, w = width(t.leaf, font);
        if (mark(t) || t === hover) { c.beginPath(); c.arc(x, y, r + 4, 0, 7); c.strokeStyle = C.pr; c.lineWidth = 2.5; c.stroke(); }
        if (!room(x + r + 3, y - 7, w + 4, 14) && !must) return;
        c.textAlign = "left"; c.font = font; halo(t.leaf, x + r + 5, y, C.ink); n++;
      };
      if (P.sel) one(P.sel, true);
      if (hover && hover !== P.sel) one(hover, true);
      for (const t of P.picked) if (t !== P.sel) one(t, false);
      // Only once dots stand far enough apart for a name to belong to one.
      if (V.k * CH > 7) for (const t of P.bySize) {
        if (n > 260) break;
        if (t.into || mark(t) || t === hover || !k.shown(t)) continue;
        one(t, false);
      }
      c.textAlign = "center";
    }

    function pill(t, hot) {
      const x = sx(t.x), y = sy(t.y), K = V.k;
      if (x + (CW / 2) * K < 0 || x - (CW / 2) * K > W || y + (CH / 2) * K < 0 || y - (CH / 2) * K > H) return;
      if (drag?.tag === t) return;
      c.globalAlpha = k.shown(t) ? 1 : 0.18;
      if (t.into) {
        c.textAlign = "left"; c.fillStyle = colours.muted;
        c.beginPath(); c.arc(x - (CW / 2 - 10) * K, y, 3 * K, 0, 7); c.fill();
        const f = face(11 * K); c.font = f;
        c.fillText(cut(`${t.leaf}: part of ${t.into.short}`, f, (CW - 34) * K), x - (CW / 2 - 20) * K, y);
      } else pillAt(t, x - (CW / 2 - PW / 2 - 6) * K, y, K, hot);
      c.globalAlpha = 1;
    }

    // One tag at (x, y), the middle of its pill, with its labels branching off.
    function pillAt(t, x, y, K, hot, bare) {
      const C = colours, hue = t.g.hue;
      const kids = bare ? [] : [...t.members.map((m) => [m.short, true]), ...t.labels.map((l) => [k.labelName(l), false])];
      const most = kids.length > 3 ? 2 : kids.length;
      const rows = kids.slice(0, most);
      if (kids.length > most) rows.push([`+${kids.length - most} more`, null]);
      const gap = 24 * K, f = face(11.5 * K), x1 = x + (PW / 2) * K, x2 = x1 + 20 * K;
      c.lineWidth = Math.max(0.7, 1.3 * K); c.strokeStyle = C.g(hue, 0.55);
      c.beginPath();
      rows.forEach((_, i) => { const yy = y + (i - (rows.length - 1) / 2) * gap; c.moveTo(x1, y); c.bezierCurveTo(x1 + 11 * K, y, x2 - 11 * K, yy, x2, yy); });
      c.stroke();
      c.textAlign = "left";
      rows.forEach(([name, part], i) => {
        c.font = f; c.fillStyle = part ? C.g(hue) : part === null ? C.muted : C.ink;
        c.fillText(cut(part ? `= ${name}` : name, f, 100 * K), x2 + 4 * K, y + (i - (rows.length - 1) / 2) * gap);
      });
      round(x - (PW / 2) * K, y - (PH / 2) * K, PW * K, PH * K, (PH / 2) * K);
      c.fillStyle = mark(t) ? C.g(hue) : C.dark ? C.gray : C.bg; c.fill();
      c.lineWidth = (hot || mark(t) ? 2.6 : 1.5) * Math.max(0.7, K); c.strokeStyle = C.g(hue); c.stroke();
      c.textAlign = "center"; c.fillStyle = mark(t) ? C.bg : C.ink;
      const bf = face(12.5 * K, 700), count = t.items === null ? "" : `${t.exact ? "" : "\u2264"}${num(t.items)}`;
      const line = count && K > 0.75;
      c.font = bf; c.fillText(cut(t.leaf, bf, (PW - 18) * K), x, y - (line ? 5 : 0) * K);
      if (line) { c.font = face(9.5 * K); c.globalAlpha *= 0.75; c.fillText(count, x, y + 8 * K); c.globalAlpha = k.shown(t) ? 1 : 0.18; }
    }

    // -- the small overview, and where you are ------------------------------
    function overview() {
      const s = 132, r = P.place.r, z = s / (2 * r), C = colours;
      mini.hidden = V.k < fit() * 1.4;
      if (mini.hidden) return;
      mc.setTransform(dpr, 0, 0, dpr, 0, 0); mc.clearRect(0, 0, s, s);
      for (const g of P.place.groups) { mc.beginPath(); mc.arc(s / 2 + g.x * z, s / 2 + g.y * z, Math.max(1, g.r * z), 0, 7); mc.fillStyle = C.g(g.hue, 0.55); mc.fill(); }
      const w = Math.max(5, (W / V.k) * z), hh = Math.max(5, (H / V.k) * z);
      mc.strokeStyle = C.ink; mc.lineWidth = 1.5;
      mc.strokeRect(s / 2 + V.x * z - w / 2, s / 2 + V.y * z - hh / 2, w, hh);
    }

    function where() {
      const g = V.k > fit() * 1.4 ? P.place.groups.find((q) => Math.hypot(V.x - q.x, V.y - q.y) < q.r && q.r * V.k > Math.min(W, H) * 0.3) : null;
      const q = g && g.clusters.find((x) => x.name && Math.hypot(V.x - x.x, V.y - x.y) < x.r && x.r * V.k > Math.min(W, H) * 0.3);
      const key = `${g ? g.name : ""}|${q ? q.name : ""}`;
      if (key === crumbKey && crumbs.childNodes.length) return;
      crumbKey = key;
      const b = (name, fn) => h("button", { type: "button", onclick: fn }, name);
      fill(crumbs, b("Whole map", () => whole(true)), ...(g ? ["\u203a", b(g.name, () => around(g))] : []), ...(q ? ["\u203a", b(q.name, () => around(q))] : []));
    }

    // -- finding what is under the pointer ----------------------------------
    function under(px, py, not) {
      const x = wx(px), y = wy(py);
      for (const g of P.place.groups) {
        if (Math.hypot(x - g.x, y - g.y) > g.r) continue;
        const pills = V.k >= PILLS;
        let best = null, bd = Infinity;
        for (const q of g.clusters) {
          if (Math.hypot(x - q.x, y - q.y) > q.r + 20) continue;
          for (const t of q.tags) {
            if (t === not || !k.shown(t)) continue;
            if (pills) { if (Math.abs(x - t.x) < CW / 2 - 4 && Math.abs(y - t.y) < CH / 2 - 6) return { tag: t, g, q }; continue; }
            const d = Math.hypot(x - t.x, y - t.y) * V.k;
            if (!t.into && d < Math.max(9, dot(t) + 4) && d < bd) { best = t; bd = d; }
          }
          // Dots closer together than a fingertip aren't targets: the area is.
          return { tag: V.k * CH > 7 ? best : null, g, q };
        }
        return { g };
      }
      return {};
    }

    // -- pointer, wheel and keys --------------------------------------------
    const fingers = new Map();
    let press = null, hold = 0, pinch = null;
    const at = (e) => { const r = cv.getBoundingClientRect(); return { x: e.clientX - r.left, y: e.clientY - r.top }; };

    function edge() { // holding a tag at the edge moves the map
      const m = 46, d = drag;
      const push = (v, max) => v < m ? (v - m) / m : v > max - m ? (v - max + m) / m : 0;
      const dx = push(d.x, W), dy = push(d.y, H);
      if (!dx && !dy) { d.pan = false; return; }
      V.x += (clamp(dx, -1, 1) * 14) / V.k; V.y += (clamp(dy, -1, 1) * 14) / V.k; bound();
      aim();
    }
    function aim() { const o = under(drag.x, drag.y, drag.tag).tag; drag.over = o && k.top(o) !== drag.tag ? k.top(o) : null; if (drag.over && !inView(drag.over)) drag.over = null; }
    function pickUp(p) { drag = { tag: press.on, x: p.x, y: p.y, over: null, pan: false }; press.moved = true; cv.classList.add("grab"); aim(); draw(); }
    function drop() { drag = null; box = null; press = null; pinch = null; clearTimeout(hold); cv.classList.remove("grab"); }

    cv.addEventListener("pointerdown", (e) => {
      if (e.button) return;
      const p = at(e);
      fly = null;
      try { cv.setPointerCapture(e.pointerId); } catch { /* already gone */ }
      fingers.set(e.pointerId, p);
      if (fingers.size === 2) {
        const [a, b] = [...fingers.values()];
        drop(); pinch = { d: Math.hypot(a.x - b.x, a.y - b.y), x: (a.x + b.x) / 2, y: (a.y + b.y) / 2 };
        return;
      }
      const u = under(p.x, p.y);
      press = { ...p, from: { ...V }, on: u.tag && !u.tag.into ? u.tag : null, touch: e.pointerType === "touch", moved: false };
      if (press.touch && press.on && V.k >= PILLS && !P.picking) hold = setTimeout(() => { if (press && !press.moved) { navigator.vibrate?.(15); pickUp(p); } }, 420);
    });
    cv.addEventListener("pointermove", (e) => {
      const p = at(e);
      if (!fingers.has(e.pointerId)) {
        const t = V && !fly ? under(p.x, p.y).tag || null : null;
        if (t !== hover) { hover = t; cv.style.cursor = t ? "pointer" : ""; draw(); }
        return;
      }
      fingers.set(e.pointerId, p);
      if (pinch && fingers.size === 2) {
        const [a, b] = [...fingers.values()];
        const d = Math.hypot(a.x - b.x, a.y - b.y), x = (a.x + b.x) / 2, y = (a.y + b.y) / 2;
        V.x -= (x - pinch.x) / V.k; V.y -= (y - pinch.y) / V.k;
        zoomAt(x, y, d / Math.max(1, pinch.d));
        pinch = { d, x, y };
        return;
      }
      if (!press) return;
      if (drag) { drag.x = p.x; drag.y = p.y; drag.pan = true; aim(); draw(); return; }
      if (!press.moved && Math.hypot(p.x - press.x, p.y - press.y) < 5) return;
      clearTimeout(hold);
      if (P.picking && !press.touch) { press.moved = true; box = { a: { x: press.x, y: press.y }, b: p }; draw(); return; }
      if (!press.moved && press.on && !press.touch && V.k >= PILLS) { pickUp(p); return; }
      press.moved = true;
      V.x = press.from.x - (p.x - press.x) / V.k; V.y = press.from.y - (p.y - press.y) / V.k;
      moved();
    });
    const up = (e) => {
      if (!fingers.delete(e.pointerId)) return;
      const was = press, d = drag, b = box;
      drop();
      if (e.type === "pointercancel" || !was) { draw(); return; }
      if (d) { if (d.over) k.merge([d.tag, d.over], d.over); draw(); return; }
      if (b) {
        const x1 = wx(Math.min(b.a.x, b.b.x)), x2 = wx(Math.max(b.a.x, b.b.x)), y1 = wy(Math.min(b.a.y, b.b.y)), y2 = wy(Math.max(b.a.y, b.b.y));
        for (const t of P.tags) if (!t.into && k.shown(t) && t.x > x1 && t.x < x2 && t.y > y1 && t.y < y2) P.picked.add(t);
        k.picked(); draw(); return;
      }
      if (was.moved) return;
      const u = under(was.x, was.y);
      if (u.tag) { if (P.picking) k.toggle(u.tag); else k.open(k.top(u.tag)); } else if (u.q && u.q.r * V.k < Math.min(W, H) * 0.4) around(u.g.r * V.k < Math.min(W, H) * 0.3 ? u.g : u.q);
      else if (u.g && u.g.r * V.k < Math.min(W, H) * 0.4) around(u.g);
      else if (!P.picking) k.open(null);
    };
    cv.addEventListener("pointerup", up);
    cv.addEventListener("pointercancel", up);
    cv.addEventListener("pointerleave", () => { if (hover && !fingers.size) { hover = null; draw(); } });
    cv.addEventListener("dblclick", (e) => { const p = at(e); if (!under(p.x, p.y).tag) { const x = wx(p.x), y = wy(p.y); go({ x, y, k: clamp(V.k * 2.2, least(), MAX_ZOOM) }, 250); } });
    cv.addEventListener("wheel", (e) => {
      e.preventDefault(); fly = null;
      const p = at(e), unit = e.deltaMode === 1 ? 16 : 1;
      zoomAt(p.x, p.y, Math.exp(clamp(-e.deltaY * unit * (e.ctrlKey ? 0.01 : 0.0022), -0.5, 0.5)));
    }, { passive: false });

    cv.addEventListener("keydown", (e) => {
      if (e.ctrlKey || e.metaKey || e.altKey) return;
      const way = { ArrowLeft: [-1, 0], ArrowRight: [1, 0], ArrowUp: [0, -1], ArrowDown: [0, 1] }[e.key];
      if (way) next(...way);
      else if (e.key === "+" || e.key === "=") zoomBy(1.4);
      else if (e.key === "-") zoomBy(1 / 1.4);
      else if (e.key === "0" || e.key === "Home") whole(true);
      else if (e.key === "/") document.getElementById("tm-q")?.focus();
      else if (e.key === "Escape") { if (drag) { drop(); draw(); } else k.open(null); }
      else if (e.key === " " && P.picking && P.sel) k.toggle(P.sel);
      else if (e.key === "Enter" && P.sel) el.parentNode.parentNode.querySelector(".tm-panel")?.focus();
      else if ((e.key === "m" || e.key === "M") && P.sel) el.parentNode.parentNode.querySelector(".tm-acts button")?.click();
      else return;
      e.preventDefault();
    });

    // The nearest tag that way from the open one (or from the middle).
    function next(dx, dy) {
      const o = P.sel || { x: V.x, y: V.y };
      let best = null, bd = Infinity;
      for (const t of P.tags) {
        if (t === P.sel || t.into || !k.shown(t)) continue;
        const x = t.x - o.x, y = t.y - o.y, along = x * dx + y * dy, side = Math.abs(x * dy) + Math.abs(y * dx);
        if (P.sel && along <= 1) continue;
        const d = P.sel ? along + side * 2.5 : Math.hypot(x, y);
        if (d < bd) { bd = d; best = t; }
      }
      if (best) { k.open(best); show(best, false); }
    }

    let sliding = false;
    const slide = (e) => { const r = mini.getBoundingClientRect(), z = (2 * P.place.r) / r.width; V.x = (e.clientX - r.left - r.width / 2) * z; V.y = (e.clientY - r.top - r.height / 2) * z; fly = null; moved(); };
    mini.addEventListener("pointerdown", (e) => { sliding = true; mini.setPointerCapture(e.pointerId); slide(e); });
    mini.addEventListener("pointermove", (e) => { if (sliding) slide(e); });
    for (const ev of ["pointerup", "pointercancel"]) mini.addEventListener(ev, () => { sliding = false; });

    // For the browser tests: where a tag is on the screen, and one timed frame.
    el.tmap = { at: (name) => { const t = P.tags.find((x) => x.name === name); return { x: sx(t.x - (V.k >= PILLS ? CW / 2 - PW / 2 - 6 : 0)), y: sy(t.y), k: V.k }; }, time: () => { const t = performance.now(); paint(); c.getImageData(0, 0, 1, 1); return performance.now() - t; }, view: (v) => { if (v) { fly = null; V = { ...v }; bound(); paint(); } return { ...V }; } };

    return { el, draw, show, stop, focus: () => cv.focus({ preventScroll: true }) };
  }

  return { screen, layout, read };
})();
