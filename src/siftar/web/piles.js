// Siftar's web page, the "What am I missing?" card on Your own tags: search for
// piles of look-alike photos without tags, look at a few of one, give it a name.
//
// Only numbers come here. The pictures of a look are shown one at a time on the
// marking screen (accuracy.js), like every other picture.
"use strict";

(window.siftarPages = window.siftarPages || []).push((app) => {
  const { h, btn, pill, num, when, api, act, confirmDialog, checkLine, instanceId, render } = app;

  const photos = (n) => `${num(n)} ${n === 1 ? "photo" : "photos"}`;

  // Why a search found nothing.
  const FOUND_NONE = {
    no_safety_model: "This needs an active model with the child-safety labels, so that nothing unsafe is ever looked at here. Switch one on in Models, look at your photos with it, then search again.",
    no_piles: "Siftar found no piles. The photos without tags are all different, or there are too few alike (a pile needs at least 20).",
  };
  // Why the last look at a pile ended before its pictures were there.
  const LOOK_ENDED = {
    stopped: "The last time, getting the pictures was stopped.",
    failed: "The last time, Siftar couldn't get the pictures. Its job says more: look in Jobs.",
    models_changed: "A model was switched, so the last look was ended.",
    no_safety_model: FOUND_NONE.no_safety_model,
    nothing_to_ask: "None of this pile's pictures may be shown any more. Search again.",
    pictures_no_folder: "Siftar found no memory folder for the pictures. The Accuracy page says what to add.",
    pictures_not_ram: "The folder for the pictures is on a disk, not in memory. The Accuracy page says what to add.",
  };
  let most = "0"; // the choice, kept while the page refreshes itself

  // Asks for a name. Resolves to the new tag's id, or null.
  function nameDialog(pile, data) {
    return new Promise((resolve) => {
      const name = h("input.in", { id: "pile-name", type: "text", maxlength: 64, autocomplete: "off", "aria-describedby": "pile-name-note" });
      const words = h("input.in", { id: "pile-words", type: "text", maxlength: data.phrase_max, autocomplete: "off", "aria-describedby": "pile-words-note" });
      const slot = h("div.slot");
      const d = h("dialog.wide", { "aria-labelledby": "pile-t" });
      const close = (v) => { d.close(); d.remove(); resolve(v); };
      const go = h("button.btn", { type: "submit" }, "Make the tag");
      const form = h("form.stack", { onsubmit: (e) => {
        e.preventDefault();
        act(go, slot, async () => {
          const r = await api(`piles/${pile.id}/name`, { name: name.value, phrase: words.value.trim() || null });
          close(r.id);
        });
      } },
      h("h2", { id: "pile-t" }, `Name pile ${pile.number}`),
      h("p.say", "The pile becomes one of your own tags. Its photos are the examples, without the ones you said no to or weren't sure about."),
      h("label.f", { for: "pile-name" }, "Name of the new tag", name),
      h("p.note", { id: "pile-name-note" }, `Siftar learns it as ${data.parent}/${data.family}/<name>. Nothing is tagged until you switch it on and approve a dry run.`),
      h("label.f", { for: "pile-words" }, "Describe it in words (optional)", words),
      h("p.note", { id: "pile-words-note" }, "Like “a red kite flying over a beach”. It helps Siftar’s first guess."),
      slot,
      h("div.end", btn("Cancel", { kind: "g", onclick: () => close(null) }), go));
      d.append(form);
      d.addEventListener("cancel", (e) => { e.preventDefault(); close(null); });
      document.body.appendChild(d);
      d.showModal();
      name.focus();
    });
  }

  function pileRow(p, data, slot) {
    const said = p.yes + p.no + p.unsure;
    const o = p.open;
    const ready = o && o.state === "ready";
    const lines = [h("b", `Pile ${p.number}`), h("span", photos(p.photos))];
    if (said) lines.push(h("span.meta", `You looked at ${num(said)}: ${num(p.yes)} belong, ${num(p.no)} don't, ${num(p.unsure)} not sure.`));
    if (o) {
      lines.push(h("span.meta", ready ? (o.list_unread ? "No picture is shown until Siftar has read your Leave alone list." : `${num(o.answered)} of ${num(o.total)} answered.`)
        : o.job_state === "paused" ? "This is waiting: its job is paused. Look in Jobs to see why."
          : o.job_state === "pending" ? "Waiting for Siftar's worker to start." : "Getting the pictures ready."));
    } else if (LOOK_ENDED[p.last_code]) lines.push(h("span.why.warn", LOOK_ENDED[p.last_code]));

    const acts = [];
    if (ready && !o.list_unread) acts.push(h("a.btn", { href: `#/teach/${o.id}` }, o.answered ? "Carry on" : "Start looking"));
    if (o) {
      const stop = btn(ready ? "End this look" : "Stop", { kind: "g" });
      stop.addEventListener("click", () => act(stop, slot, async () => {
        await api(ready ? `teach/rounds/${o.id}/end` : `jobs/${o.job}/stop`, {});
        render(true);
      }));
      acts.push(stop);
    } else {
      const look = btn(said ? "Look again" : "Look at a few", { kind: said ? "g" : "o", icon: "target", disabled: Boolean(data.pictures) });
      look.addEventListener("click", () => act(look, slot, async () => { await api(`piles/${p.id}/look`, {}); render(true); }));
      acts.push(look);
    }
    if (said) {
      const name = btn("Name it…", { kind: ready ? "o" : undefined, icon: "pencil", disabled: Boolean(o) && !ready });
      name.addEventListener("click", async () => { if (await nameDialog(p, data)) render(true); });
      acts.push(name);
    }
    if (!o) {
      const not = btn("Not useful", { kind: "g" });
      not.addEventListener("click", () => act(not, slot, async () => {
        const yes = await confirmDialog({
          title: `Leave out pile ${p.number}?`, ok: "Leave it out",
          body: "Siftar won't offer these photos again, until you press Forget these piles. Nothing changes in Immich.",
        });
        if (yes) { await api(`piles/${p.id}/hide`, {}); render(true); }
      }));
      acts.push(not);
    }
    return h("div.wait.airq", h("div.t", ...lines), h("div.acts", ...acts));
  }

  // The job that searches, while there is one.
  function jobLine(job, slot) {
    const stop = btn("Stop", { kind: "g" });
    stop.addEventListener("click", () => act(stop, slot, async () => { await api(`jobs/${job.id}/stop`, {}); render(true); }));
    const say = job.state === "paused" ? "The search is paused. Its job says why."
      : job.state === "pending" ? "The search waits for Siftar's worker."
        : "Siftar is searching. You can leave this page.";
    return [h("p.say", say), h("div.gate", h("a.btn.o", { href: `#/plan/${job.id}` }, `Job #${job.id}`), stop)];
  }

  // What the last search went by, and what it could not cover.
  function searchLines(v) {
    const s = v.search;
    const out = [h("p.note", `Searched ${when(s.at)}: ${photos(s.photos)} with ${s.most ? `at most ${num(s.most)} tags` : "no tag at all"}.`)];
    if (s.waiting) out.push(h("p.note", `${photos(s.waiting)} still ${s.waiting === 1 ? "waits" : "wait"} for a model to look at ${s.waiting === 1 ? "it" : "them"}, so ${s.waiting === 1 ? "it isn't" : "they aren't"} counted. Look at photos first to include them.`));
    if (s.photos > s.compared) out.push(h("p.note", `That is more than Siftar compares with each other at once. It took ${num(s.compared)} at random to find the piles, then sorted the rest into them.`));
    if (!v.current) out.push(checkLine("warn", "These piles are out of date", "Your models, your tag mapping or your Leave alone list changed since. Search again to see piles."));
    else if (FOUND_NONE[s.code]) out.push(h("p.say", FOUND_NONE[s.code]));
    else if (!v.piles.length) out.push(h("p.say", "Every pile of this search is named or left out."));
    return out;
  }

  function pilesCard(data) {
    const inst = data.piles[instanceId()] ? instanceId() : Object.keys(data.piles)[0];
    if (!inst) return null;
    const v = data.piles[inst];
    const can = data.servers[inst];
    const slot = h("div.slot");
    const out = [h("p.say", "Siftar looks for piles of photos that look alike and have no tag yet. You look at a few of a pile, give it a name, and it becomes one of your own tags.")];
    if (!can.ml) out.push(checkLine("warn", "Needs Immich's machine-learning address", "Add it in Settings > Immich servers, so Siftar can use Immich's picture model."));
    if (!can.safety_model) out.push(checkLine("warn", "Needs a model with the child-safety labels", "Siftar only compares photos such a model has checked. Switch one on in Models."));
    if (data.pictures) out.push(checkLine("warn", "One thing to add first", LOOK_ENDED[data.pictures]));
    if (v.job) out.push(...jobLine(v.job, slot));
    else {
      const pick = h("select.in", { id: "pile-most", onchange: () => { most = pick.value; } },
        h("option", { value: "0", selected: most === "0" }, "No tag at all"),
        h("option", { value: "2", selected: most === "2" }, "At most 2 tags"));
      const go = btn(v.search ? "Search again" : "Find untagged photos", { icon: "search", kind: v.piles.length && v.current ? "o" : undefined, disabled: !can.ml || !can.safety_model });
      go.addEventListener("click", () => act(go, slot, async () => {
        await api("piles", { instance: inst, most: Number(pick.value) });
        render(true);
      }));
      out.push(h("label.f", { for: "pile-most" }, "Photos with", pick), h("div.gate", go));
      if (!v.search) out.push(h("p.note", "The first search can take a while: Immich's picture model reads every photo without a tag once. Nothing changes in Immich."));
    }
    if (v.search) out.push(...searchLines(v));
    if (v.current && !v.job) for (const p of v.piles) out.push(pileRow(p, data, slot));
    if ((v.kept || v.hidden) && !v.job) {
      const forget = btn("Forget these piles…", { kind: "g", icon: "trash" });
      forget.addEventListener("click", () => act(forget, slot, async () => {
        const yes = await confirmDialog({
          title: "Forget these piles?", ok: "Forget them", danger: true,
          body: ["Siftar deletes the piles, your answers about them and the numbers it kept to compare the photos. Piles you left out can come back. Tags you made from a pile stay."],
        });
        if (yes) { await api("piles/forget", { instance: inst }); render(true); }
      }));
      out.push(h("p.note", "Siftar deletes the piles by itself 30 days after the search."), h("div.gate", forget));
    }
    const state = v.job && ({ paused: pill("Paused", "warn"), pending: pill("Queued") }[v.job.state] || pill("Searching", "p"));
    return h("section.card.stack", h("h2", "What am I missing? ", state), ...out, slot);
  }

  window.SiftarPiles = { card: pilesCard, nameDialog };
});
