// Siftar's web page, the "Duplicate videos Immich misses" card on Rules: read
// Immich's list, read and compare the videos, and say which ones are the same.
//
// Only lengths, sizes and ids come here, never a picture or a name: each video
// links to its page in Immich instead.
"use strict";

(window.siftarPages = window.siftarPages || []).push((app) => {
  const { h, btn, pill, num, when, api, act, confirmDialog, checkLine, render, S } = app;

  const videos = (n) => `${num(n)} ${n === 1 ? "video" : "videos"}`;

  // Why a search ended before it had anything to compare.
  const ENDED = {
    no_safety_model: "This needs an active model with the child-safety labels, so that only videos such a model has checked are compared. Switch one on in Models, look at your videos with it, then search again.",
  };

  function long(s) {
    const t = Math.round(s);
    const two = (n) => String(n).padStart(2, "0");
    const hours = Math.floor(t / 3600);
    const min = Math.floor((t % 3600) / 60);
    return hours ? `${hours}:${two(min)}:${two(t % 60)}` : `${min}:${two(t % 60)}`;
  }
  function big(b) {
    if (b === null) return "size not known";
    const [n, unit] = b >= 1e9 ? [b / 1e9, "GB"] : b >= 1e6 ? [b / 1e6, "MB"] : [b / 1e3, "KB"];
    return `${n >= 10 ? Math.round(n) : n.toFixed(1)} ${unit}`;
  }

  function videoLine(inst, v, extra) {
    const url = (S.status?.instances || []).find((i) => i.id === inst)?.url;
    const dims = v.width && v.height ? `${v.width} × ${v.height}` : "dimensions not known";
    return h("li.dupv",
      h("span", `${long(v.length)} long, ${big(v.size)}, ${dims}`),
      url ? h("a", { href: `${url.replace(/\/+$/, "")}/photos/${v.id}`, target: "_blank", rel: "noreferrer" }, "Open in Immich") : h("span.note", v.id),
      extra || null);
  }

  function doing(b, slot, path, body, ask) {
    b.addEventListener("click", () => act(b, slot, async () => {
      if (ask && !(await confirmDialog(ask))) return;
      await api(path, body || {});
      render(true);
    }));
    return b;
  }

  function openRow(inst, g, n, slot) {
    const some = g.videos.length > 2;
    const lines = g.videos.map((v) => videoLine(inst, v, some
      ? doing(btn("Not this one", { kind: "g" }), slot, `dup-videos/${g.id}/apart`, { only: v.id }) : null));
    return h("div.wait.airq", { "data-k": `dup-${g.id}`, "data-v": JSON.stringify(g) },
      h("div.t", h("b", `Group ${n}: ${videos(g.videos.length)}`), h("ul", ...lines)),
      h("div.acts",
        doing(btn("Same video", { kind: "o", icon: "check" }), slot, `dup-videos/${g.id}/same`),
        doing(btn(some ? "None are the same" : "Not the same", { kind: "g" }), slot, `dup-videos/${g.id}/apart`)));
  }

  function sameRow(inst, g, slot) {
    const back = doing(btn("Take back", { kind: "g" }), slot, `dup-videos/${g.id}/back`, null, {
      title: "Take back “Same video”?", ok: "Take it back",
      body: "The duplicates rule leaves these videos alone from now on. In an album, the next rules run takes them out again. A stack stays: undo it in History, or take it apart in Immich.",
    });
    return h("div.wait.airq", { "data-k": `dup-${g.id}`, "data-v": JSON.stringify(g) },
      h("div.t", g.skipped
        ? h("span", "A group with a video that Siftar may not change now. The rule leaves the whole group out.")
        : h("ul", ...g.videos.map((v) => videoLine(inst, v)))),
      h("div.acts", back));
  }

  // The step under way, or the button for the next one.
  function searchPart(v, slot) {
    const s = v.search;
    if (v.job) {
      const what = v.job.step === "list" ? "reading Immich's list of videos" : "reading and comparing videos";
      const say = v.job.state === "paused" ? "The search is paused. Its job says why."
        : v.job.state === "pending" ? "The search waits for Siftar's worker."
          : `Siftar is ${what}. You can leave this page.`;
      return [h("p.say", say), h("div.gate", h("a.btn.o", { href: `#/plan/${v.job.id}` }, `Job #${v.job.id}`),
        doing(btn("Stop", { kind: "g" }), slot, `jobs/${v.job.id}/stop`))];
    }
    const out = [];
    const listed = s && s.state === "listed" && !s.code && v.current;
    const find = doing(btn(s ? "Search again" : "Find duplicate videos", { icon: "search", kind: listed || v.open.length ? "o" : undefined }), slot, "dup-videos", { instance: v.instance });
    if (s && !v.current) {
      out.push(checkLine("warn", "This search is out of date", "Your models, your tag mapping or your Leave alone list changed since. Search again to see what it finds."));
    } else if (s && s.code) {
      out.push(checkLine("warn", "Nothing was compared", ENDED[s.code]));
    } else if (listed && s.videos === 0) {
      out.push(h("p.say", "No two videos that Siftar may compare are about the same length, so there is nothing to read."));
    } else if (listed) {
      const more = s.unsized ? ` Immich gave no size for ${videos(s.unsized)}, so it can be more.` : "";
      out.push(checkLine(null, s.fetch ? `${videos(s.fetch)} to read, about ${big(s.bytes)}` : "Nothing new to read",
        s.fetch ? `Siftar reads each one from Immich once, over your own network, and deletes it straight away. Immich may send smaller copies, so it is often less.${more} You can stop and continue it.`
          : "Siftar read these videos before. It only has to compare them."));
      out.push(h("div.gate", doing(btn(s.fetch ? "Read and compare them" : "Compare them", { icon: "play" }), slot, "dup-videos/read", { instance: v.instance }), find));
      return out;
    }
    if (!s) out.push(h("p.note", "First Siftar only reads Immich's list, to tell you how many videos it would have to read. Nothing changes in Immich."));
    out.push(h("div.gate", find));
    return out;
  }

  function dupsCard(v, rule) {
    const slot = h("div.slot");
    const s = v.search;
    const done = s && s.state === "done" && v.current && !v.job;
    const out = [
      h("p.say", "Immich compares one picture of each video, so it misses most compressed or shortened copies. Siftar compares how the whole video moves, and shows you which ones look the same. You decide."),
      h("p.note", "It compares the picture, not the sound: two versions with other sound look the same. Videos that hardly move, or whose movement repeats itself, aren't compared."),
      ...searchPart(v, slot),
    ];
    if (done) {
      out.push(h("p.note", `Compared ${videos(s.videos)}, ${when(s.at)}.`));
      if (!v.open.length) out.push(h("p.say", "No groups are waiting for you."));
    }
    if (v.open.length) {
      out.push(h("h3.second", "Do these look the same to you?"),
        h("p.note", "Look at each one in Immich before you say so. Two videos made from one animated template can look the same to Siftar."),
        ...v.open.map((g, i) => openRow(v.instance, g, i + 1, slot)));
    }
    if (v.same.length) {
      out.push(h("h3.second", "You said these are the same"),
        rule ? h("p.note", rule.stack
          ? "The next rules run stacks each group, after its dry run. A stack shows one video, a favourite or else the largest, and hides the others behind it. Take back doesn't undo a stack: History does."
          : "The next rules run puts them in your album for duplicates, after its dry run.")
          : checkLine("warn", "Nothing happens to them yet", "Choose what to do with duplicates under Album clean-ups, Duplicates Immich found, and save your rules."),
        ...v.same.map((g) => sameRow(v.instance, g, slot)));
    }
    const forget = [];
    if (s && !v.job) {
      forget.push(doing(btn("Forget this search…", { kind: "g", icon: "trash" }), slot, "dup-videos/forget", { instance: v.instance }, {
        title: "Forget this search?", ok: "Forget it", danger: true,
        body: "Siftar deletes the groups you haven't answered and the numbers it kept to compare the videos. The next search has to read them all again. What you said stays.",
      }));
    }
    if (v.apart) {
      forget.push(doing(btn("Forget what I said was not the same…", { kind: "g" }), slot, "dup-videos/forget-apart", { instance: v.instance }, {
        title: "Forget what was not the same?", ok: "Forget it",
        body: "The next search can offer those videos again.",
      }));
    }
    if (s) out.push(h("p.note", "Siftar deletes the search by itself after 30 days. What you said stays until you take it back."));
    if (forget.length) out.push(h("div.gate", ...forget));
    const state = v.job && ({ paused: pill("Paused", "warn"), pending: pill("Queued") }[v.job.state] || pill("Searching", "p"));
    return h("section.card.stack", h("h2", "Duplicate videos Immich misses ", state), ...out, slot);
  }

  window.SiftarDups = { card: dupsCard };
});
