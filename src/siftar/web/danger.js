// Siftar's web page, Settings > Danger zone: clear previews, or clear everything
// but the settings. The page only asks; Siftar's worker does it between jobs.
"use strict";

(window.siftarPages = window.siftarPages || []).push((app) => {
  const { h, btn, card, num, when, api, act, confirmDialog, passwordDialog, checkLine, busyBar, SETTINGS_SECTIONS } = app;

  const some = (n, one, many) => `${num(n)} ${n === 1 ? one : many}`;
  const POLL_MS = 2000;
  const FAILED = {
    clear_busy: "A job started first. Nothing was cleared. Wait until it is done, or stop it, then try again.",
    clear_fault: "Something went wrong, so nothing was cleared. Siftar's log has the reason.",
  };

  let root = null;

  const underWay = (v) => ["waiting", "running"].includes(v.last?.state);

  function paint(v) {
    root.replaceChildren(...[lastCard(v), previewsCard(v), everythingCard(v)].filter(Boolean));
    if (underWay(v)) setTimeout(follow, POLL_MS);
  }

  async function follow() {
    const here = root;
    if (!here?.isConnected) return;
    try {
      const v = await api("clear");
      if (here === root && here.isConnected) paint(v);
    } catch {
      setTimeout(follow, POLL_MS);
    }
  }

  function lastCard(v) {
    const x = v.last;
    if (!x) return null;
    const all = x.what === "everything";
    if (underWay(v)) {
      return h("section.card.stack", { role: "status" }, h("h2", all ? "Clearing everything" : "Clearing previews"), busyBar("Clearing"),
        h("p.note", all ? "This can take a few minutes on a large library. You can leave this page." : "This takes a moment."));
    }
    if (x.state === "failed") return card(null, checkLine("err", "Not cleared", FAILED[x.code] || FAILED.clear_fault));
    return card(null, checkLine("ok", all ? "Everything is cleared" : `${some(x.counts?.previews || 0, "preview", "previews")} cleared`,
      `Finished ${when(x.at)}.${all ? " Your settings are as they were, but tagging and sorting new uploads is off. To start again, open Overview and go through Tag your library." : ""}`));
  }

  function clearButton(v, label, what, dialog, slot) {
    const b = btn(label, { kind: "x", icon: "trash", disabled: v.busy || underWay(v), onclick: () => act(b, slot, async () => {
      // Clearing everything asks for the password again, like the sign-in settings.
      const yes = await (what === "everything" ? passwordDialog : confirmDialog)({ ...dialog, danger: true });
      if (yes) paint(await api("clear", { what, ...(what === "everything" ? { password: yes.password } : {}) }));
    }) });
    return h("div.head", b);
  }

  const busyNote = (v) => (v.busy && !underWay(v)
    ? h("p.note.warn", "A job is running or in the queue. Wait until it is done, or stop it on the ", h("a", { href: "#/jobs" }, "Jobs page"), ".") : null);

  function previewsCard(v) {
    const slot = h("div.slot", { role: "status" });
    const n = some(v.previews, "preview", "previews");
    return h("section.card.stack", h("h2", "Clear previews"),
      h("p.say", "Removes dry runs you never wrote for real, also paused and stopped ones, and the counts on the Tag map. Nothing in Immich changes, and a new dry run makes it all again."),
      h("p.note", `${n} to clear. What your models found in your photos stays, so the next dry run is quick. Two kinds of dry run stay too: one that a nightly job relies on, and one that waits for your answer about a tag on nearly everything.`),
      busyNote(v),
      clearButton(v, "Clear previews", "previews", {
        title: "Clear previews?", ok: "Clear previews",
        body: `This removes ${n}. To write one of them for real, you would have to run it again.`,
      }, slot), slot);
  }

  function everythingCard(v) {
    const slot = h("div.slot", { role: "status" });
    const e = v.everything;
    const runs = v.kept_runs
      ? `${some(v.kept_runs, "real run", "real runs")}, so you can still undo what is in Immich. To take that out of Immich too, undo it in History first. Undone rules runs stay as well, so Siftar doesn't sort those photos again by itself.`
      : "Real runs with changes that are still in Immich. There are none now.";
    return h("section.card.stack", h("h2", "Clear everything, keep the settings"),
      h("p.say", "Siftar forgets your library and starts over. It doesn't change or delete anything in Immich: your photos, albums and tags stay as they are."),
      h("div.g2",
        h("div", h("h3", "Goes"), h("ul",
          h("li", `The list of ${some(e.items, "item", "items")} and what your models found in them. Finding it again can take hours.`),
          h("li", `${some(e.jobs, "job", "jobs")}, previews and finished undos.`),
          h("li", `Accuracy answers, piles and duplicate video searches (${some(e.answers, "answer", "answers")}).`),
          h("li", "Tagging and sorting new uploads is switched off, as every photo would look new."),
          h("li", "What AI apps asked for and did, except changes you can still undo."))),
        h("div", h("h3", "Stays"), h("ul",
          h("li", "All settings: servers, sign-in, models, rules, tag mapping, merges, the Leave alone list, notifications and AI access."),
          h("li", "Tags you taught, with their examples and your answers. Also duplicates you said aren't, and piles you called not useful."),
          h("li", runs),
          h("li", "What the child-safety filter stopped.")))),
      h("p.note", "Backups that Siftar made of its database at updates aren't touched. They are in the backups folder in its data folder."),
      busyNote(v),
      clearButton(v, "Clear everything", "everything", {
        title: "Clear everything?", ok: "Clear everything",
        body: ["This can't be undone. Your settings, the tags you taught and everything in Immich stay.",
          "Tagging and sorting new uploads is switched off until you have looked at a new dry run and switch it on again. Nightly jobs wait for a new dry run too."],
      }, slot), slot);
  }

  async function section() {
    root = h("div.sec");
    paint(await api("clear"));
    return [root];
  }

  SETTINGS_SECTIONS.push(["danger", "Danger zone", section]);
});
