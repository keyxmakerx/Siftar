/* How the page moves, and how the quiet refresh changes it. Loaded before
 * app.js. No names or numbers of its own: it only puts one set of elements in
 * place of another.
 */
"use strict";

window.SiftarMotion = (() => {
  const fmt = new Intl.NumberFormat();

  // Movement is short, and only where something changed. All of it is off when
  // the system asks for less motion.
  const CALM = matchMedia("(prefers-reduced-motion: reduce)");

  // Resolves once it is over (at once when there is no movement).
  async function move(el, frames, ms = 200, more = {}) {
    if (CALM.matches || !el.animate) return;
    await el.animate(frames, { duration: ms, easing: "cubic-bezier(.2,.7,.2,1)", ...more }).finished.catch(() => {});
  }
  const riseIn = (el, by = 8, ms = 220) => move(el, [{ opacity: 0, transform: `translateY(${by}px)` }, { opacity: 1, transform: "none" }], ms);
  const fadeOut = (el) => move(el, [{ opacity: 1 }, { opacity: 0 }], 200, { fill: "forwards" });

  // Rows that change places slide there. Each row has its place in data-at.
  // rows() gives them, before and after change(), and goes(place) says where
  // the row at that place ends up.
  function slideRows(rows, goes, change) {
    const at = (x) => Number(x.dataset.at);
    const top = (x) => x.getBoundingClientRect().top;
    const from = new Map(rows().map((x) => [goes(at(x)), top(x)]));
    change();
    for (const x of rows()) {
      const by = from.has(at(x)) ? from.get(at(x)) - top(x) : 0;
      if (by) move(x, [{ transform: `translateY(${by}px)` }, { transform: "none" }], 220);
    }
  }

  // A number that changed counts to its new value.
  const counting = new WeakMap();
  function countTo(el, from, to) {
    cancelAnimationFrame(counting.get(el));
    if (CALM.matches) { el.textContent = fmt.format(to); return; }
    const t0 = performance.now();
    const go = (t) => {
      const f = Math.min(1, Math.max(0, (t - t0) / 700));
      el.textContent = fmt.format(Math.round(from + (to - from) * (1 - (1 - f) ** 3)));
      if (f < 1) counting.set(el, requestAnimationFrame(go));
    };
    counting.set(el, requestAnimationFrame(go));
  }

  // -------------------------------------------------------- quiet refresh

  // A box ticked since doesn't show in the markup.
  function same(was, now) {
    if (!was.isEqualNode(now)) return false;
    if (!(now instanceof Element)) return true;
    const boxes = (x) => (x.matches("input") ? [x] : [...x.querySelectorAll("input")]);
    const old = boxes(was);
    return boxes(now).every((x, i) => x.checked === old[i].checked);
  }

  // The quiet refresh builds the page anew and then puts only what differs in
  // place of the old, so bars glide, numbers count, and text you selected
  // stays selected.
  //
  // Buttons, fields and the slots for their messages have code behind them
  // that knows more than they show: which job they are for, or what a dry run
  // counted. So as soon as anything on the page differs, all of them are
  // replaced, except in a keyed part. data-k says which thing such a part is
  // about, and data-v holds everything its buttons act on or quote that can
  // change. While both are the same, and each button, field and slot in the
  // part is the same and in the same place, they stay. A keyed part without
  // data-v keeps none: its key only says which thing it is. A key on a button,
  // field or slot itself does nothing, as nothing would check what it acts on.
  const CODED = "button, input, select, textarea, .slot";
  const keyed = (n) => n instanceof Element && n.hasAttribute("data-k") && !n.matches(CODED);
  const coded = (n) => n instanceof Element && (n.matches(CODED) || [...n.children].some((x) => !keyed(x) && coded(x)));
  const loose = (n) => !keyed(n) && coded(n);
  const kindOf = (n) => (!(n instanceof Element) ? String(n.nodeType)
    : keyed(n) ? `${n.tagName} ${n.getAttribute("data-k")}` : `${n.tagName} .${n.classList[0] || ""}`);
  const labelOf = (b) => [b.className, b.disabled, b.title, b.getAttribute("aria-label"), b.textContent].join("|");

  // Whether the buttons, fields and slots in a keyed part can stay.
  function fits(was, now) {
    const old = [...was.childNodes].filter(loose);
    const next = [...now.childNodes].filter(loose);
    return old.length === next.length && old.every((x, i) => {
      const y = next[i];
      if (same(x, y)) return true;
      if (kindOf(x) !== kindOf(y)) return false;
      if (x.matches("button")) return labelOf(x) === labelOf(y);
      return x.matches(".slot") || (!x.matches(CODED) && fits(x, y));
    });
  }

  // The node to show for the new one: the old one brought up to date, if it can be.
  function renew(was, now) {
    if (same(was, now)) return was;
    if (kindOf(was) !== kindOf(now)) return now;
    if (!(now instanceof Element)) { was.data = now.data; return was; }
    if (was.matches("button")) return was; // fits() made sure of it
    if (was.matches("svg, input, select, textarea")) return now;
    const keep = !keyed(now) || (now.hasAttribute("data-v") && was.getAttribute("data-v") === now.getAttribute("data-v") && fits(was, now));
    const from = Number(was.getAttribute("data-n"));
    for (const { name } of [...was.attributes]) if (!now.hasAttribute(name) && name !== "style") was.removeAttribute(name);
    // The page's own rules forbid setting a style attribute as text.
    for (const { name, value } of now.attributes) if (name !== "style" && was.getAttribute(name) !== value) was.setAttribute(name, value);
    if (was.style.cssText !== now.style.cssText) was.style.cssText = now.style.cssText;
    if (now.hasAttribute("data-n")) {
      const to = Number(now.getAttribute("data-n"));
      if (from !== to) countTo(was, from, to);
      return was;
    }
    patch(was, [...now.childNodes], keep);
    return was;
  }

  // keep = the buttons, fields and slots right in el stay (see fits).
  function patch(el, kids, keep) {
    const old = [...el.childNodes];
    const had = new Set(old.filter(keyed).map((x) => x.getAttribute("data-k")));
    let at = 0;
    // The old node that k continues. One that has to stay is never passed over.
    const twin = (k) => {
      if (loose(k)) return keep ? old.findIndex((x, i) => i >= at && loose(x)) : -1;
      for (let i = at; i < old.length; i += 1) {
        if (loose(old[i])) { if (keep) return -1; continue; }
        if (kindOf(old[i]) === kindOf(k)) return i;
        if (keyed(old[i]) && !keyed(k)) return -1;
      }
      return -1;
    };
    for (const k of kids) {
      const hit = twin(k);
      if (hit < 0) {
        el.insertBefore(k, old[at] || null);
        if (keyed(k) && !had.has(k.getAttribute("data-k"))) riseIn(k);
        continue;
      }
      while (at < hit) { old[at].remove(); at += 1; }
      const stays = renew(old[at], k);
      if (stays !== old[at]) old[at].replaceWith(stays);
      at += 1;
    }
    while (at < old.length) { old[at].remove(); at += 1; }
  }

  // Bring el up to date with next, an element that holds what el should hold.
  // What you folded open or shut stays so; data-fold says which part it is.
  function update(el, next) {
    const folds = new Map([...el.querySelectorAll("details")].map((x) => [x.getAttribute("data-fold"), x]));
    for (const x of next.querySelectorAll("details")) {
      const was = x.hasAttribute("data-fold") && folds.get(x.getAttribute("data-fold"));
      if (was && was.hasAttribute("open")) x.setAttribute("open", "");
      else if (was) x.removeAttribute("open");
    }
    const old = [...el.childNodes];
    const kids = [...next.childNodes];
    if (old.length !== kids.length || !old.every((x, i) => same(x, kids[i]))) patch(el, kids, false);
  }

  // Whose turn it is to show a page: the last one that asked. Only a quiet
  // refresh never overtakes a page that is still opening, which would then
  // miss its start at the top. It waits, and done() says that one did.
  function turns() {
    let last = 0;
    let opening = 0;
    let waits = false;
    return {
      take(full) {
        if (!full && opening) { waits = true; return 0; }
        last += 1;
        if (full) { opening = last; waits = false; }
        return last;
      },
      mine: (t) => t === last,
      done(t) {
        if (t !== opening) return false;
        opening = 0;
        return waits;
      },
    };
  }

  return { move, riseIn, fadeOut, slideRows, update, turns };
})();
