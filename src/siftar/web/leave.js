// Siftar's web page, Settings > Leave alone: albums, people and own tags that
// Siftar never touches, and what the check for people under 18 found.
//
// The worker reads the list from Immich. Names of albums and people aren't
// known here: each links to its page in Immich instead.
"use strict";

(window.siftarPages = window.siftarPages || []).push((app) => {
  const { h, btn, pill, card, num, when, api, act, confirmDialog, checkLine, instanceId, S, SETTINGS_SECTIONS } = app;

  const KIND = { album: "Album", person: "Person", tag: "Tag" };
  const PATH = { album: "albums", person: "people" };
  const ASK = {
    album: ["Address of the album", "Open the album in Immich and copy the address of its page."],
    person: ["Address of the person", "Open the person in Immich and copy the address of their page."],
    tag: ["Tag", "Its full name as in Immich, such as Family/Trips. Tags below it count too."],
  };
  const items = (n) => `${num(n)} ${n === 1 ? "item" : "items"}`;
  const POLL_MS = 4000;

  let root = null;
  let kind = "album";

  function paint(v, line) {
    root.replaceChildren(listCard(v, line), minorsCard(v));
    if (v.reading) setTimeout(() => follow(v.instance), POLL_MS);
  }

  // The worker is reading the list: look again until it has.
  async function follow(instance) {
    const here = root;
    if (!here?.isConnected || instance !== instanceId()) return;
    if (here.querySelector("input.in")?.value || document.querySelector("dialog[open]")) {
      setTimeout(() => follow(instance), POLL_MS);
      return;
    }
    try {
      const v = await api(`leave-alone?instance=${encodeURIComponent(instance)}`);
      if (here === root && here.isConnected) paint(v);
    } catch { /* the page says so itself when Siftar doesn't answer */ }
  }

  function entryRow(v, e, slot) {
    const url = (S.status?.instances || []).find((i) => i.id === v.instance)?.url;
    const what = e.kind === "tag" ? h("b", e.target)
      : url ? h("a", { href: `${url.replace(/\/+$/, "")}/${PATH[e.kind]}/${e.target}`, target: "_blank", rel: "noreferrer" }, "Open in Immich")
        : h("span.note", e.target);
    const state = e.state === "ok" ? items(e.items || 0)
      : e.state === "gone" ? [pill("Not found", "err"), h("div.note", e.kind === "person"
        ? "Immich shows no photos of this person. Maybe they were merged into someone else."
        : "It isn't in Immich any more.")]
        : e.state === "refused" ? [pill("Not allowed", "err"), h("div.note", e.kind === "tag" ? "The API key may not read tags (tag.read)." : "The API key may not read this (asset.read and album.read).")]
          : pill("Being read");
    const off = btn("Take off", { kind: "g", onclick: () => act(off, slot, async () => {
      const yes = await confirmDialog({
        title: "Take this off the list?", ok: "Take off",
        body: "Siftar's next jobs can change these items again. Dry runs from before don't count any more, so each job needs a new one first.",
      });
      if (yes) paint(await api(`leave-alone/${e.id}/remove`, {}), checkLine("ok", "Taken off the list."));
    }) });
    return h("tr", h("td", KIND[e.kind]), h("td", what), h("td", state), h("td.r", off));
  }

  function listCard(v, line) {
    const slot = h("div.slot", { role: "status" }, line || null);
    const bad = v.entries.some((e) => ["gone", "refused"].includes(e.state));
    const again = btn("Read the list again", { kind: "g", onclick: () => act(again, slot, async () => paint(await api("leave-alone/read", { instance: v.instance }))) });
    const target = h("input.in", { id: "leave-target", type: "text", required: true, maxlength: "2000", autocomplete: "off", spellcheck: "false", "aria-describedby": "leave-help" });
    const label = h("span", ASK[kind][0]);
    const help = h("p.note", { id: "leave-help" }, ASK[kind][1]);
    const pick = h("select.in", { id: "leave-kind", onchange: () => {
      kind = pick.value;
      label.textContent = ASK[kind][0];
      help.textContent = ASK[kind][1];
    } }, ...Object.entries({ album: "An album", person: "A person", tag: "One of your own tags" }).map(([k, t]) => h("option", { value: k, selected: k === kind }, t)));
    const add = h("button.btn", { type: "submit" }, "Add");
    const form = h("form.stack", { onsubmit: (e) => {
      e.preventDefault();
      act(add, slot, async () => paint(await api("leave-alone", { instance: v.instance, kind, target: target.value }),
        checkLine("ok", "Added.", "It counts from now on, also for jobs that are waiting.")));
    } },
    h("div.g2", h("label.f", { for: "leave-kind" }, "Add to the list", pick), h("label.f", { for: "leave-target" }, label, target)),
    help, h("div.head", add));
    return h("section.card.stack", h("h2", "Leave alone"),
      h("p.say", `Siftar never changes the photos and videos in these albums, of these people or with these tags on ${v.instance}. It doesn't tag, move, copy, stack or describe them, and it doesn't show them on the Accuracy page.`),
      h("p.note", "What Siftar did to them before stays, and you can still undo it in History."),
      bad ? checkLine("warn", "Siftar can't read all of this list", "Jobs that would change photos on this server wait until it can. Put it right in Immich, or take the entry off, then read the list again.") : null,
      v.entries.length ? h("div.scroll", h("table",
        h("thead", h("tr", h("th", "What"), h("th", "Which"), h("th", "Covers"), h("th.r", ""))),
        h("tbody", ...v.entries.map((e) => entryRow(v, e, slot))))) : h("p.note", "Nothing is on the list yet."),
      v.entries.length ? h("div.head", h("p.note", v.unread && !bad ? "Siftar's worker is reading the list." : `${items(v.items)} left alone.`), bad ? again : null) : null,
      form, slot);
  }

  function minorsCard(v) {
    const b = v.birthdays;
    const state = b.state === "ok"
      ? checkLine("ok", b.items ? `${items(b.items)} of someone who was under 18` : "No items of someone who was under 18", `Last checked ${when(b.at)}.`)
      : b.state === "unavailable"
        ? checkLine("warn", "The birthday check can't run on this server", "Immich didn't tell Siftar about birthdays. Check that the API key may read photos (asset.read). The rest of the child-safety filter works as always.")
        : h("p.note", "Not checked yet. Siftar looks when the next job starts.");
    return h("section.card.stack", h("h2", "Photos of anyone under 18"),
      h("p.say", "Siftar gives nothing to a photo or video of someone who was under 18 when it was taken, and takes off what it had put there. It doesn't copy or move them to another server either. This is part of the child-safety filter. It is always on."),
      state,
      h("p.note", "It only knows people who have a birthday in Immich. To add one, open the person in Immich and choose Set date of birth. Siftar keeps only a yes or no for each item, never a birthday, name or age."));
  }

  async function section() {
    root = h("div.sec");
    const inst = instanceId();
    if (!inst) return [card("Leave alone", h("p.say", "Add an Immich server first, in Immich servers."))];
    paint(await api(`leave-alone?instance=${encodeURIComponent(inst)}`));
    return [root];
  }

  SETTINGS_SECTIONS.splice(2, 0, ["leave", "Leave alone", section]);
});
