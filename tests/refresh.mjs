// Checks the quiet refresh in motion.js, for test_web.py. It has just enough of a
// browser's document to run on its own, and prints what it found as JSON.

globalThis.window = {};
globalThis.matchMedia = () => ({ matches: true });
globalThis.cancelAnimationFrame = () => {};
class Node {
  parent = null;
  remove() { const l = this.parent.childNodes; l.splice(l.indexOf(this), 1); this.parent = null; }
  replaceWith(n) { this.parent.insertBefore(n, this); this.remove(); }
}
class Text extends Node {
  nodeType = 3;
  constructor(data) { super(); this.data = data; }
  get textContent() { return this.data; }
  isEqualNode(o) { return o.nodeType === 3 && o.data === this.data; }
}
class Element extends Node {
  nodeType = 1; childNodes = []; map = new Map(); style = { cssText: "" }; checked = false;
  constructor(tag) { super(); this.tagName = tag.toUpperCase(); }
  get attributes() { return [...this.map].map(([name, value]) => ({ name, value })); }
  get children() { return this.childNodes.filter((n) => n.nodeType === 1); }
  get className() { return this.map.get("class") || ""; }
  get classList() { return this.className.split(" ").filter(Boolean); }
  get textContent() { return this.childNodes.map((n) => n.textContent).join(""); }
  set textContent(t) { this.childNodes = []; this.insertBefore(new Text(t), null); }
  get disabled() { return this.map.has("disabled"); }
  get title() { return this.map.get("title") || ""; }
  hasAttribute(k) { return this.map.has(k); }
  getAttribute(k) { return this.map.has(k) ? this.map.get(k) : null; }
  setAttribute(k, v) { if (k === "style") throw new Error("style as text"); this.map.set(k, v); }
  removeAttribute(k) { this.map.delete(k); }
  matches(sel) { return sel.split(", ").some((x) => (x[0] === "." ? this.classList.includes(x.slice(1)) : this.tagName === x.toUpperCase())); }
  querySelectorAll(sel) { return this.children.flatMap((c) => [...(c.matches(sel) ? [c] : []), ...c.querySelectorAll(sel)]); }
  insertBefore(n, ref) { if (n.parent) n.remove(); const l = this.childNodes; l.splice(ref ? l.indexOf(ref) : l.length, 0, n); n.parent = this; }
  isEqualNode(o) {
    return o.nodeType === 1 && o.tagName === this.tagName && o.style.cssText === this.style.cssText
      && o.map.size === this.map.size && [...this.map].every(([k, v]) => o.map.get(k) === v)
      && o.childNodes.length === this.childNodes.length && this.childNodes.every((c, i) => c.isEqualNode(o.childNodes[i]));
  }
}
Object.assign(globalThis, { Element, Node });
await import(process.argv[2]);
const { update, turns } = window.SiftarMotion;
const h = (sel, attrs, ...kids) => {
  const [tag, ...cls] = sel.split("."), el = new Element(tag);
  if (cls.length) el.setAttribute("class", cls.join(" "));
  for (const [k, v] of Object.entries(attrs)) {
    if (k === "css") el.style.cssText = v;
    else if (k === "about") el.about = v; // what a button's code knows, and doesn't show
    else el.setAttribute(k, v);
  }
  for (const k of kids) el.insertBefore(typeof k === "string" ? new Text(k) : k, null);
  return el;
};
const page = (...kids) => h("main", {}, ...kids);
const find = (el, sel) => el.querySelectorAll(sel);
const say = {};

// A running job's card: the bar and Stop stay, the text and width follow.
const job = (id, state, pct, text = `${pct}%`) => h("section.card", { "data-k": `job-${id}`, "data-v": state },
  h("h3", {}, `Job ${id}`), h("div.act", {}, h("button.btn", {}, "Stop")),
  h("div.bar", {}, h("div", { css: `width: ${pct}%` })), h("p", {}, text), h("div.slot", {}));
let p = page(job(7, "running", 10));
let [bar] = find(p, ".bar"), [stop] = find(p, "button"), [slot] = find(p, ".slot");
slot.insertBefore(new Text("an old message"), null);
update(p, page(job(8, "pending", 0), job(7, "running", 20)));
say.glides = find(p, ".bar")[1] === bar && bar.children[0].style.cssText === "width: 20%" && find(p, "p")[1].textContent === "20%";
say.kept = find(p, "button")[1] === stop && find(p, ".slot")[1] === slot && slot.textContent === "";
say.order = find(p, "h3").map((x) => x.textContent).join();

// Another state means other buttons, even when they look the same. The rest
// of the card is still the same card, so its bar goes on from where it was.
const card = find(p, ".card")[1];
update(p, page(job(7, "paused", 25)));
say.state = find(p, "button").length === 1 && find(p, "button")[0] !== stop && find(p, ".slot")[0] !== slot;
say.goes_on = find(p, ".card")[0] === card && find(p, ".bar")[0] === bar && bar.children[0].style.cssText === "width: 25%";

// The same state again, but the job moved on in between: its question quotes
// new counts, and the button looks as it did.
const held = (at, n) => page(h("section.card", { "data-k": "job-7", "data-v": `paused judge_holds ${at}` },
  h("div.act", {}, h("button.btn", { about: n }, "Confirm and continue")), h("div.slot", {})));
p = held("10:00", 40);
update(p, held("10:00", 40));
const first = find(p, "button")[0].about;
update(p, held("10:05", 90));
say.held = `${first} ${find(p, "button")[0].about}`;

// Rows that look alike but are about different days: never the old button.
const day = (d) => h("tr", {}, h("td", {}, d), h("td", {}, h("button.btn", {}, "Undo this day")));
const days = (...d) => page(h("button.chip", {}, "All"), h("section.card", {}, h("table", {}, ...d.map(day))), h("div.slot", {}));
p = days("Monday");
const [chip, undo] = find(p, "button"), [msg] = find(p, ".slot");
update(p, days("Monday"));
say.alike = find(p, "button")[1] === undo;
const now = days("Tuesday", "Monday"), fresh = [...find(now, "button"), ...find(now, ".slot")];
update(p, now);
const got = [...find(p, "button"), ...find(p, ".slot")];
say.together = got.length === 4 && got.every((x, i) => x === fresh[i]) && ![chip, undo, msg].some((x) => got.includes(x));

// A card with the same letters, while only another part of the page changed:
// its switch asks about dry run 13, and the newer one is 16.
const uploads = (say_, run) => page(h("p", {}, say_), h("section.card", {}, h("h2", {}, "Tag new uploads"), h("input", { about: run }), h("div.slot", {})));
p = uploads("Dry run 13 is ready.", 13);
update(p, uploads("Dry run 16 is ready.", 16));
say.elsewhere = find(p, "input")[0].about;

// The same for a heading's button, when only the line under it changed.
const paused = (why) => page(h("div.head", {}, h("h1", {}, "Real run"), h("button.btn", { about: why }, "Confirm and continue")), h("p", {}, `Paused: ${why}.`));
p = paused("large");
update(p, paused("shift"));
say.reason = find(p, "button")[0].about;

// A box ticked since is put back to what Siftar says.
const sw = (on) => { const i = h("input", {}); i.checked = on; return page(h("label", {}, i, "Tag new uploads")); };
p = sw(true);
update(p, sw(false));
say.box = find(p, "input")[0].checked === false;

// Around things that stay, parts can come and go.
const mixed = (...k) => page(h("section.card", { "data-k": "mixed", "data-v": "" }, h("div.head", {}, h("button", {}, "New")), ...k.map((x) => h("p", {}, x)), h("div.slot", {})));
p = mixed("a", "b");
const [add] = find(p, "button"), [note] = find(p, ".slot");
for (const l of [["b"], [], ["c", "d", "e"]]) update(p, mixed(...l));
say.around = p.textContent === "Newcde" && find(p, "button")[0] === add && find(p, ".slot")[0] === note;

// A keyed part that doesn't say what its buttons act on keeps none of them.
const bare = (n) => page(h("section.card", { "data-k": "bare" }, h("p", {}, n), h("button", {}, "Open")));
p = bare("1");
const [bareBtn] = find(p, "button"), [bareCard] = find(p, ".card");
update(p, bare("2"));
say.unnamed = find(p, "button")[0] !== bareBtn && find(p, ".card")[0] === bareCard;

// A key on a button, field or slot itself keeps nothing either.
const self = (n) => page(h("p", {}, n), ...["button", "select", "div.slot"].map((x) => h(x, { "data-k": x, "data-v": "" }, "Open")));
p = self("1");
const selves = [...find(p, "button"), ...find(p, "select"), ...find(p, ".slot")];
update(p, self("2"));
say.itself = selves.length === 3 && ![...find(p, "button"), ...find(p, "select"), ...find(p, ".slot")].some((x) => selves.includes(x));

// What you folded open or shut stays so, also next to a change.
const fold = (name, open, text) => h("details", { "data-fold": name, ...(open ? { open: "" } : {}) }, h("summary", {}, "More"), h("p", {}, text));
const folds = (text, bad) => page(h("p", {}, text), fold("counts", false, text), fold("steps", true, text), fold(bad ? "health-bad" : "health", bad, text));
p = folds("a", false);
find(p, "details")[0].setAttribute("open", "");
find(p, "details")[1].removeAttribute("open");
update(p, folds("b", true));
say.folds = find(p, "details").map((x) => x.hasAttribute("open")).join();

// A quiet refresh never overtakes a page that is still opening. It comes after.
const turn = turns();
const quiet = turn.take(false), open = turn.take(true);
say.waits = [turn.take(false), turn.mine(quiet), turn.mine(open), turn.done(quiet), turn.done(open), turn.take(false) > open].join();
// The last page asked for wins, and the one before doesn't end its wait.
const one = turn.take(true), two = turn.take(true);
say.last = [turn.done(one), turn.mine(one), turn.take(false), turn.mine(two), turn.done(two)].join();

console.log(JSON.stringify(say));
