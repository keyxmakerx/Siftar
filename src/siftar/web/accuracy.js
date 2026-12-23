/* The Accuracy page: how often each model is right, from the operator's own
 * answers, and the marking screen that asks for them. Your own tags uses the
 * same screen to ask yes or no about the pictures a tag is least sure of.
 *
 * The marking screen is the only place where Siftar shows a picture. It comes
 * from api/check (or api/teach) /items/<id>/picture, is never stored by the page, and is gone
 * from Siftar's memory soon after the answer. app.js calls the function below
 * with its helpers; nothing here runs by itself. */
"use strict";

(window.siftarPages = window.siftarPages || []).push((app) => {
  const { h, icon, btn, pill, card, head, bar, busyBar, num, when, span, api, act, confirmDialog, switchBox, errorLine, instanceId, render, move, SCREENS, S } = app;
  const BLUR = "siftar.check.blur"; // localStorage: "1" when pictures start blurred

  const leaf = (tag) => tag.split("/").pop();
  const pictures = (n) => `${num(n)} ${n === 1 ? "picture" : "pictures"}`;
  const answers = (n) => `${num(n)} ${n === 1 ? "answer" : "answers"}`;

  // "8 in 10", in words that don't promise more than a sample can.
  function inTen(share) {
    if (share >= 0.95) return "Nearly all";
    if (share < 0.05) return "Almost none";
    return `About ${Math.max(1, Math.min(9, Math.round(share * 10)))} in 10`;
  }

  // Why the last check ended without its answers, in plain words.
  const ENDED = {
    stopped: "The last check was stopped before its pictures were ready.",
    failed: "The last check couldn't get its pictures. Its job says more: look in Jobs.",
    models_changed: "The last check was ended because a model was switched. What you answered still counts.",
    no_safety_model: "Checks need an active model with the child-safety labels, so that nothing unsafe is ever shown here. Switch one on in Models and score your pictures with it, then try again.",
    nothing_to_check: "There was nothing to check: no picture would get a tag now. Score your pictures with a model first (Jobs > New job).",
    pictures_no_folder: "The last check found no memory folder for its pictures.",
    pictures_not_ram: "The last check stopped because its picture folder is on a disk, not in memory.",
  };

  // A second opinion is a yes or no from a large model, not a tagger.
  const modelName = (m) => (m.second_opinion ? `Second opinion (${m.model})` : m.model);

  // ------------------------------------------------------------- results page

  function range(f) {
    const fill = h("i");
    const mark = h("b");
    fill.style.left = `${f.low * 100}%`;
    fill.style.width = `${Math.max(1, (f.high - f.low) * 100)}%`;
    mark.style.left = `${f.share * 100}%`;
    return h("div.rng", { "aria-hidden": "true" }, fill, mark);
  }

  const outOf100 = (f) => `${Math.round(f.low * 100)} to ${Math.round(f.high * 100)}`;
  const tone = (f) => (f.share >= 0.9 ? "ok" : f.share >= 0.7 ? "warn" : "err");

  function modelsCard(q) {
    const row = (name, f, lead) => h("tr",
      h("td", lead ? h("b", name) : name),
      h("td.n", `${num(f.right)} of ${num(f.of)}`, f.few ? h("div.note", "Few answers") : null),
      h("td.w", range(f)),
      h("td.r.n", outOf100(f)));
    return card("How often each model is right",
      h("div.scroll.acc", h("table",
        h("thead", h("tr", h("th", "Model"), h("th", "Right"), h("th.w", "Likely range"), h("th.r", "Out of 100"))),
        h("tbody", row("All tags together", q.overall, true), ...q.models.map((m) => row(modelName(m), m))))),
      h("p.note", `From your last quick check, ${when(q.at)}. A tag that two models agree on counts for both. The range is where the true figure most likely is; more answers make it narrower.`));
  }

  // What to do about a cutoff, in one cell.
  function advice(a) {
    if (!a) return h("span.note", "No cutoff to change: it answers yes or no");
    if (a.state === "good") return "Good as it is";
    if (a.state === "few") return h("span.note", "Too few answers to say. Check it again.");
    if (a.state === "none") return ["No cutoff gets this right often enough", h("div.note", "Ask for two models to agree on it (Tag map), or stop using this model for it.")];
    return [`${num(a.right)} of ${num(a.of)} right at ${a.at.toFixed(2)}`,
      h("div.note", `This model then gives the tag to about ${num(a.pictures_then)} pictures, not ${num(a.pictures_now)}, and keeps ${a.kept >= 0.95 ? "nearly all" : `about ${Math.round(a.kept * 100)} in 100`} of the right ones.`),
      a.own_tag ? h("div.note", "Set it with the strictness slider in Your own tags.") : null];
  }

  const usable = (list) => list.flatMap((t) => t.sources
    .filter((s) => s.advice?.state === "raise" && !s.advice.own_tag)
    .map((s) => ({ tag: t.tag, model: s.model, label: s.label, from: s.cutoff, at: s.advice.at })));

  // Save the suggested cutoffs, which starts a dry run to look at.
  function useButton(list, inst, slot) {
    const all = usable(list);
    if (!all.length) return null;
    const b = btn(all.length === 1 ? "Use 1 suggested cutoff" : `Use ${num(all.length)} suggested cutoffs`);
    b.addEventListener("click", async () => {
      const yes = await confirmDialog({
        title: all.length === 1 ? "Use this cutoff?" : "Use these cutoffs?", ok: "Use and start a dry run",
        body: ["Siftar saves the new cutoffs, for all your servers, and starts a dry run so you can see what would change. Nothing changes in Immich until you write it for real. You can switch back.",
          h("ul", ...all.map((x) => h("li", `${x.tag}, ${x.model}: ${x.from.toFixed(2)} to ${x.at.toFixed(2)}`)))],
      });
      if (!yes) return;
      act(b, slot, async () => {
        const r = await api("check/cutoffs", { instance: inst, cutoffs: all.map(({ model, label, at }) => ({ model, label, at })) });
        location.hash = `#/plan/${r.job}`;
      });
    });
    return b;
  }

  function backButton(inst, slot) {
    const b = btn("Switch back to the old cutoffs", { kind: "g", icon: "undo" });
    b.addEventListener("click", () => act(b, slot, async () => {
      const r = await api("check/cutoffs/back", { instance: inst });
      location.hash = `#/plan/${r.job}`;
    }));
    return b;
  }

  function tagsCard(list, start, busy, inst, canBack) {
    const slot = h("div.slot");
    const rows = list.flatMap((t) => t.sources.map((s, i) => {
      const again = i ? null : btn("Check again", { kind: "g", disabled: busy });
      again?.addEventListener("click", () => start(again, "tag", t.tag));
      return h("tr",
        h("td", i ? null : h("span.tag", t.tag)),
        h("td", modelName(s)),
        h("td.n", s.figure
          ? [pill(`${Math.round(s.figure.share * 100)}%`, tone(s.figure)), h("div.note", `${answers(s.figure.of)}${s.figure.few ? ", so a rough figure" : ""}`)]
          : h("span.note", "No answers at this cutoff")),
        h("td.n", s.figure ? outOf100(s.figure) : ""),
        h("td.n", s.advice ? s.cutoff.toFixed(2) : "", s.advice?.state === "raise" ? [" to ", h("b.up", s.advice.at.toFixed(2))] : null),
        h("td.adv", advice(s.advice)),
        h("td.r", again));
    }));
    const use = useButton(list, inst, slot);
    return card(null,
      h("div.gate.top-r", h("h2", "Tags you checked"), canBack ? backButton(inst, slot) : null, use), slot,
      h("div.scroll.acc.tg", { tabindex: "0", role: "region", "aria-label": "Tags you checked" }, h("table",
        h("thead", h("tr", h("th", "Tag"), h("th", "Model"), h("th", "Right"), h("th", "Out of 100"), h("th", "Cutoff"), h("th", "Suggestion"), h("th.r", h("span.vh", "Again")))),
        h("tbody", ...rows))),
      h("p.note", "A suggested cutoff is the lowest one that is right 9 times in 10 in your answers. \"Right\" is how often a model is right about the tag at the cutoff in use now. This finds wrong tags well. It says little about pictures that should have the tag and don't."));
  }

  function nextCard(list, start, busy) {
    // One check at a time: while one is open, a list of buttons you can't
    // press would only be in the way.
    if (busy) return h("p.note", `${num(list.length)} more tags are worth a check. They show here once the check above is done.`);
    const row = (p) => {
      const b = btn("Check", { kind: "o" });
      b.setAttribute("aria-label", `Check ${p.tag}`);
      b.addEventListener("click", () => start(b, "tag", p.tag));
      return h("div.wait", h("div.t", h("b", p.tag),
        h("span", `On ${pictures(p.pictures)}${p.wrong ? `. You marked it wrong ${p.wrong === 1 ? "once" : `${num(p.wrong)} times`} in the quick check` : ""}.`)), b);
    };
    const rest = list.slice(4);
    return card("Check next", ...list.slice(0, 4).map(row),
      rest.length ? h("details.fold", { "data-fold": "check-next" }, h("summary", `${num(rest.length)} more`), ...rest.map(row)) : null);
  }

  function openCard(o, slot) {
    const what = o.kind === "tag" ? `Checking ${o.tag}` : "Quick check";
    const where = o.instance === instanceId() ? "" : ` on ${o.instance}`;
    if (o.state === "ready" && o.list_unread) {
      const end = btn("End this check", { kind: "g" });
      end.addEventListener("click", () => act(end, slot, async () => { await api(`check/rounds/${o.id}/end`, {}); render(true); }));
      return h("section.card.stack", h("h2", what + where),
        h("p.say", "No picture is shown until Siftar has read your ", h("a", { href: "#/settings/leave" }, "Leave alone list"), ". That takes a moment after you change it. If it stays like this, look there."),
        h("div.gate", end), slot);
    }
    if (o.state === "ready") {
      const go = h("a.btn", { href: "#/accuracy/mark" }, o.answered ? "Carry on" : "Start answering");
      const end = btn("End this check", { kind: "g" });
      end.addEventListener("click", () => act(end, slot, async () => { await api(`check/rounds/${o.id}/end`, {}); render(true); }));
      return h("section.card.stack", h("h2", what + where),
        h("p.say", o.answered ? `${num(o.answered)} of ${num(o.total)} answered.` : `${pictures(o.total)} ready.`,
          o.carried ? ` ${o.carried === 1 ? "One more was" : `${num(o.carried)} more were`} answered before, so Siftar doesn't ask again.` : ""),
        bar(o.answered, o.total, "Answered"), h("div.gate", go, end), slot);
    }
    const stop = btn("Stop", { kind: "g", icon: "stop" });
    stop.addEventListener("click", () => act(stop, slot, async () => { await api(`jobs/${o.job}/stop`, {}); render(true); }));
    const line = o.job_state === "paused" ? "This is waiting: its job is paused. Look in Jobs to see why."
      : o.job_state === "pending" ? "Waiting for Siftar's worker to start."
        : o.state === "sampling" ? "Picking pictures at random." : "Getting the pictures from Immich.";
    return h("section.card.stack", h("h2", what + where), h("p.say", line),
      o.job_state === "running" ? busyBar("Getting pictures ready") : null,
      h("div.gate", h("a.btn.o", { href: `#/plan/${o.job}` }, `Job #${o.job}`), stop), slot);
  }

  function folderCard(code) {
    return h("section.card.stack", h("h2", "One thing to add first"),
      h("p.say", code === "pictures_not_ram"
        ? "The folder Siftar holds these pictures in is on a disk. It must be in memory only, so Siftar won't use it."
        : "Siftar holds the pictures you look at in memory only, in a small folder its two services share. Your compose file doesn't have it yet."),
      h("p.note", "Add the siftar-check volume to compose.yaml, for both the siftar and the web service, then start Siftar again. The lines to copy are in docs/install.md, under Accuracy check."));
  }

  function tagDialog(tags, start) {
    const pick = h("select.in", { id: "chk-tag" }, ...tags.map((t) => h("option", { value: t }, t)));
    const slot = h("div.slot");
    const d = h("dialog", { "aria-labelledby": "chk-t" });
    const close = () => { d.close(); d.remove(); };
    const go = btn("Check this tag");
    go.addEventListener("click", () => start(go, "tag", pick.value, slot, close));
    d.append(h("h2", { id: "chk-t" }, "Check one tag"),
      h("p.say", "Siftar shows about 50 pictures, some with a high score and some just under the cutoff. More if several models give this tag. You say whether the tag fits each one."),
      h("label.f", { for: "chk-tag" }, "Tag", pick), slot,
      h("div.end", btn("Cancel", { kind: "g", onclick: close }), go));
    d.addEventListener("cancel", (e) => { e.preventDefault(); close(); });
    document.body.appendChild(d);
    d.showModal();
  }

  async function results() {
    const inst = instanceId();
    if (!inst) return [head("Accuracy"), h("p.say", "Add an Immich server first, in Settings.")];
    const v = await api(`check?instance=${encodeURIComponent(inst)}`);
    const slot = h("div.slot");
    const busy = Boolean(v.open) || Boolean(v.pictures) || !v.mapping;

    const start = (button, kind, tag, at, after) => act(button, at || slot, async () => {
      await api("check", { instance: inst, kind, ...(tag ? { tag } : {}) });
      after?.();
      render(true);
    });

    const quick = btn(v.quick ? "Quick check again" : "Start a quick check", { disabled: busy });
    quick.addEventListener("click", () => start(quick, "quick"));
    const one = btn("Check one tag", { kind: "o", disabled: busy || !v.tags.length, title: v.tags.length ? undefined : "Do a quick check first" });
    one.addEventListener("click", () => tagDialog(v.tags, start));

    const out = [head("Accuracy", one, quick)];
    if (v.quick) {
      const f = v.quick.overall;
      const bad = v.quick.models.filter((m) => !m.few).sort((a, b) => a.share - b.share);
      const worst = bad.length > 1 && bad[bad.length - 1].share - bad[0].share >= 0.1 ? modelName(bad[0]) : null;
      out.push(h("p.say", h("b", inTen(f.share)), ` tags Siftar would add are right, from your ${answers(f.of)}.`,
        f.few ? " That's a rough figure so far." : "", worst ? ` ${worst} is wrong most often.` : ""));
    } else {
      out.push(h("p.say", "Find out how good the models are on your own pictures. Siftar picks 100 of the tags it would add, at random, and shows you each picture once. You say whether the tag fits. It takes about ten minutes, and you can stop and carry on later."));
    }
    out.push(slot);
    if (!v.mapping) out.push(h("section.card", h("p.say", "There is no tag mapping file yet, so there are no tags to check.")));
    if (v.pictures) out.push(folderCard(v.pictures));
    if (v.open) out.push(openCard(v.open, h("div")));
    else if (ENDED[v.last_code]) out.push(h("section.card", h("p.say", ENDED[v.last_code])));
    if (v.quick) out.push(modelsCard(v.quick));
    if (v.checked.length) out.push(tagsCard(v.checked, start, busy, inst, v.can_switch_back));
    if (v.proposed.length) out.push(nextCard(v.proposed, start, busy));
    out.push(h("p.note", "Nothing here changes Immich. Your answers stay in Siftar's own database. Pictures stopped by the child-safety filter, or not checked by it yet, are never shown."));
    if (v.answers) {
      const forget = btn("Forget all answers", { kind: "x", icon: "trash", disabled: Boolean(v.open) && v.open.state !== "ready" });
      forget.addEventListener("click", async () => {
        const yes = await confirmDialog({
          title: "Forget all answers?", danger: true, ok: "Forget them",
          body: `Siftar deletes your ${answers(v.answers)}, on every server, and the figures made from them. This can't be undone.`,
        });
        if (yes) act(forget, slot, async () => { await api("check/forget", {}); render(true); });
      });
      out.push(h("div", forget));
    }
    return out;
  }

  // ----------------------------------------------------------- marking screen

  async function mark() {
    const v = await api(`check?instance=${encodeURIComponent(instanceId())}`);
    if (!v.open || v.open.state !== "ready") {
      location.replace("#/accuracy");
      return [];
    }
    return marking(v.open.id, {
      at: "check", home: "#/accuracy",
      title: (q) => (q.kind === "tag" ? `Checking ${q.tag}` : "Quick check"),
    });
  }

  // Yes or no about one of your own tags. The address holds the round's number.
  async function teach(id) {
    const rid = Number(id);
    const first = Number.isInteger(rid) && rid > 0 ? await api(`teach/rounds/${rid}/next`) : null;
    if (!first || !["ask", "needs_pictures"].includes(first.state)) {
      location.replace("#/learned");
      return [];
    }
    if (first.kind === "pile") {
      return marking(rid, {
        at: "teach", home: "#/learned", title: (q) => `Pile ${num(q.pile.number)}`,
        question: "Does this photo belong with the others?", yes: "Yes, it belongs", no: "No, it doesn't",
        note: "The most typical photos of the pile come first, the least typical last. Your answers count once you name the pile.",
        extra: (q) => {
          const name = btn("Name this pile…", { kind: "o", icon: "pencil", disabled: !q.answered });
          name.addEventListener("click", async () => {
            if (await window.SiftarPiles.nameDialog(q.pile, await api("learned"))) location.hash = "#/learned";
          });
          return h("div", name);
        },
      });
    }
    return marking(rid, {
      at: "teach", home: "#/learned", title: (q) => `Teaching ${leaf(q.tag)}`,
      note: "These are the pictures it is least sure about. Nothing changes until you choose to learn from your answers.",
    });
  }

  // The screen itself. o: which api it asks, where it goes back to, its title.
  async function marking(rid, o) {
    const root = h("div.mark");
    const slot = h("div.slot");
    let busy = false;
    let cur = null;
    let from = null; // when the first answer of this visit was given, for the time left
    let given = 0;

    const leave = () => { location.hash = o.home; };

    // The picture leaves the way you answered: yes to the right, no to the
    // left, so a slip is easy to notice.
    const AWAY = { yes: "translateX(46px) rotate(2deg)", no: "translateX(-46px) rotate(-2deg)", unsure: "translateY(26px)" };
    const filled = () => root.querySelector(".bar div");

    // One request at a time: a second key press waits for the next picture.
    async function step(fn, answer) {
      if (busy) return;
      busy = true;
      S.acting += 1;
      S.actingAt = Date.now();
      slot.replaceChildren();
      for (const b of root.querySelectorAll("button")) b.disabled = true;
      const shot = answer ? root.querySelector(".shot") : null;
      const width = filled()?.style.width;
      try {
        const [next] = await Promise.all([fn(), shot
          ? move(shot, [{ opacity: 1, transform: "none" }, { opacity: 0, transform: AWAY[answer] }], 150, { easing: "ease-in", fill: "forwards" }) : null]);
        paint(next);
        if (width && filled()) move(filled(), [{ width }, { width: filled().style.width }], 260);
      } catch (e) {
        for (const x of shot ? shot.getAnimations() : []) x.cancel();
        for (const b of root.querySelectorAll("button")) b.disabled = false;
        slot.replaceChildren(errorLine(e, () => step(() => api(`${o.at}/rounds/${rid}/next`))));
      } finally {
        S.acting -= 1;
        busy = false;
      }
    }

    function give(answer) {
      if (!cur) return;
      const id = cur.item;
      step(async () => {
        const next = await api(`${o.at}/items/${id}/answer`, { answer });
        given += 1;
        from = from || Date.now();
        return next;
      }, answer);
    }

    const back = () => step(() => api(`${o.at}/rounds/${rid}/back`, {}));

    function left(q) {
      const todo = q.total - q.answered;
      if (!from || given < 4) return "";
      return `About ${span((todo * (Date.now() - from)) / 1000 / (given - 1))} left`;
    }

    function picture(q) {
      const hide = localStorage.getItem(BLUR) === "1";
      const img = h("img", { alt: "The picture to check", draggable: "false", src: `api/${o.at}/items/${q.item}/picture`, class: hide ? "blur" : undefined });
      const box = h("div.shot", img);
      if (hide) {
        const show = h("button.show", { type: "button" }, h("span.pill", "Tap to show"));
        show.addEventListener("click", () => { img.classList.remove("blur"); show.remove(); });
        box.append(show);
      }
      img.addEventListener("load", () => move(img, [{ opacity: 0, transform: "scale(.985)" }, { opacity: 1, transform: "none" }], 170));
      img.addEventListener("error", () => {
        if (cur !== q) return;
        box.replaceChildren(h("p.say", "This picture isn't there any more."), btn("Go on", { kind: "o", onclick: () => step(() => api(`${o.at}/rounds/${rid}/next`)) }));
      });
      return box;
    }

    function answerBtn(label, key, answer, kind) {
      return h(kind ? `button.btn.ans.${kind}` : "button.btn.ans", { type: "button", onclick: () => give(answer), "aria-keyshortcuts": key }, h("span", label), h("kbd", key));
    }

    function paint(q) {
      cur = q.state === "ask" ? q : null;
      if (q.state === "closed" || q.state === "waiting") {
        leave();
        return;
      }
      const top = head(o.title(q), btn("Stop for now", { kind: "g", onclick: leave }));
      const prog = [h("p.note.line", "Answered ", h("b.n", `${num(q.answered)} of ${num(q.total)}`), h("span", left(q))), bar(q.answered, q.total, "Answered")];
      if (q.state === "needs_pictures") {
        const again = btn("Get the pictures again");
        again.addEventListener("click", () => step(async () => { await api(`${o.at}/rounds/${rid}/pictures`, {}); return { state: "waiting" }; }));
        root.replaceChildren(top, ...prog, h("section.card.stack",
          h("p.say", "The pictures aren't in memory any more. Siftar keeps them for a day at most, and drops them when it restarts. Your answers are safe."),
          h("div", again)), slot);
        return;
      }
      root.replaceChildren(top, ...prog,
        h("div.mark-g", picture(q),
          h("div.ask",
            o.question ? h("h2", o.question) : h("h2", "Does the tag ", h("em", leaf(q.ask)), " fit this picture?"),
            !o.question && q.ask.includes("/") ? h("p.note", `Full tag: ${q.ask}`) : null,
            o.note ? h("p.note.why", o.note) : null,
            answerBtn(o.yes || "Yes, it fits", "Y", "yes"),
            answerBtn(o.no || "No, it's wrong", "N", "no", "g"),
            answerBtn("Not sure", "S", "unsure", "g"),
            h("div", btn("Undo last answer", { kind: "o", icon: "undo", disabled: !q.can_undo, onclick: back })),
            o.extra ? o.extra(q) : null,
            slot,
            switchBox("chk-blur", localStorage.getItem(BLUR) === "1", "Blur until tapped", (on) => {
              localStorage.setItem(BLUR, on ? "1" : "0");
              if (cur === q) root.querySelector(".shot").replaceWith(picture(q));
            }),
            h("p.note.why", icon("shield"), h("span", "Only you see this picture. It is held in memory only and dropped soon after you answer.")))));
    }

    function keys(e) {
      if (!root.isConnected) {
        document.removeEventListener("keydown", keys);
        return;
      }
      if (e.ctrlKey || e.metaKey || e.altKey || e.repeat || document.querySelector("dialog[open]")) return;
      if (e.target instanceof Element && e.target.matches("textarea, select, input:not([type=checkbox])")) return;
      const answer = { y: "yes", n: "no", s: "unsure" }[e.key.toLowerCase()];
      if (!answer) return;
      e.preventDefault();
      give(answer);
    }

    paint(await api(`${o.at}/rounds/${rid}/next`));
    document.addEventListener("keydown", keys);
    return [root];
  }

  SCREENS.teach = teach;
  SCREENS.accuracy = (arg) => (arg === "mark" ? mark() : results());
});
