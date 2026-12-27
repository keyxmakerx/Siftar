"""Static checks on the web page: it stays self-contained and text-only."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from siftar.api.app import WEB_DIR
from siftar.rules.model import Then, When

APP_JS = (WEB_DIR / "app.js").read_text()
ACCURACY_JS = (WEB_DIR / "accuracy.js").read_text()
AI_JS = (WEB_DIR / "ai.js").read_text()
LEAVE_JS = (WEB_DIR / "leave.js").read_text()
DANGER_JS = (WEB_DIR / "danger.js").read_text()
PILES_JS = (WEB_DIR / "piles.js").read_text()
DUPS_JS = (WEB_DIR / "dupvideo.js").read_text()
PHOTOS_JS = (WEB_DIR / "photos.js").read_text()
TRANSFERS_JS = (WEB_DIR / "transfers.js").read_text()
MAP = (WEB_DIR / "tagmap.js").read_text()
MOTION = (WEB_DIR / "motion.js").read_text()
JS = (
    APP_JS
    + ACCURACY_JS
    + AI_JS
    + LEAVE_JS
    + DANGER_JS
    + PILES_JS
    + DUPS_JS
    + PHOTOS_JS
    + TRANSFERS_JS
    + MAP
    + MOTION
)
HTML = (WEB_DIR / "index.html").read_text()
CSS = (WEB_DIR / "app.css").read_text() + (WEB_DIR / "tagmap.css").read_text()


def test_no_html_injection_sinks():
    # Values from the API go on the page as text only.
    for sink in (
        "innerHTML",
        "outerHTML",
        "insertAdjacentHTML",
        "document.write",
        "eval(",
        "new Function",
    ):
        assert sink not in JS, sink


def test_nothing_loaded_from_other_sites():
    for text in (JS, HTML, CSS):
        urls = [u.rstrip(".,") for u in re.findall(r"https?://[^\s\"')]+", text)]
        # The SVG namespace, and the example Immich addresses shown as placeholder
        # and help text on the servers screen (text, never fetched).
        allowed = (
            "http://www.w3.org/2000/svg",
            "http://immich-server:2283",
            "https://photos.example.com",
            "http://immich-machine-learning:3003",
        )
        assert all(u in allowed for u in urls), urls


def test_no_inline_script_or_style():
    # The page's CSP allows only files from Siftar itself.
    assert "<style" not in HTML
    assert re.search(r"<script(?![^>]*\bsrc=)", HTML) is None
    assert " style=" not in HTML
    assert re.search(r"\son[a-z]+=", HTML) is None


def test_server_error_text_is_never_shown():
    # Errors map fixed codes to fixed words; the server's own text isn't used.
    assert "data.error" in JS
    assert "ERRORS[data.error]" in JS
    assert "statusText" not in JS


def test_every_rule_problem_has_plain_words():
    from siftar.rules.edit import CODES

    block = JS[JS.index("const PROBLEMS = {") : JS.index("const problemWords")]
    for code in CODES:
        assert f"\n    {code}: " in block, code


def test_every_reason_an_accuracy_check_ends_has_plain_words():
    from siftar.check import job, store

    src = Path(job.__file__).read_text() + Path(store.__file__).read_text()
    ended = ACCURACY_JS[ACCURACY_JS.index("const ENDED = {") :]
    codes = set(re.findall(r'self\.code = "([a-z_]+)"', src)) | {"failed", "stopped"}
    assert "no_safety_model" in codes
    for code in codes:
        assert f"\n    {code}: " in ended, code
    errors = APP_JS[APP_JS.index("const ERRORS = {") :]
    for code in set(re.findall(r'CheckRefused\("([a-z_]+)"\)', src)):
        assert f"\n    {code}: " in errors, code


def test_every_reason_the_steps_cannot_start_has_plain_words():
    from siftar import steps

    src = Path(steps.__file__).read_text()
    codes = set(
        re.findall(
            r'"((?:mapping|models|no|steps)_(?:missing|invalid|models|\w*mapped|running))"', src
        )
    )
    assert codes >= {"mapping_missing", "no_models", "models_not_mapped", "steps_running"}
    errors = APP_JS[APP_JS.index("const ERRORS = {") :]
    for code in codes:
        assert f"\n    {code}: " in errors, code


def test_everything_about_runaway_tags_has_plain_words():
    from siftar.tagging import runaway

    card = APP_JS[APP_JS.index("const ANSWERED = {") :].split("\n")[0]
    for a in runaway.Answer:
        assert f"{a.value}: [" in card
    errors = APP_JS[APP_JS.index("const ERRORS = {") :]
    for code in ("tags_unanswered", "tags_left_out", "tag_not_asked"):
        assert f"\n    {code}: " in errors, code


def test_every_reason_about_piles_has_plain_words():
    from siftar.learned import answers, ask, find, piles

    learned = Path(find.__file__).parent
    src = (learned / "find.py").read_text()
    search = set(re.findall(r'(?:code=|if found else )"([a-z_]+)"', src))
    assert search >= {"no_safety_model", "no_piles"}
    none = PILES_JS[PILES_JS.index("const FOUND_NONE = {") : PILES_JS.index("const LOOK_ENDED")]
    for code in search:
        assert f"\n    {code}: " in none, code
    look = PILES_JS[PILES_JS.index("const LOOK_ENDED = {") :]
    codes = set(re.findall(r'self\.code = "([a-z_]+)"', Path(ask.__file__).read_text()))
    for code in codes | {"failed", "pictures_no_folder", "pictures_not_ram"}:
        assert f"\n    {code}: " in look, code
    errors = APP_JS[APP_JS.index("const ERRORS = {") :]
    src = Path(piles.__file__).read_text() + Path(answers.__file__).read_text()
    for code in set(re.findall(r'AnswersRefused\("([a-z_]+)"\)', src)) - {"invalid"}:
        assert f"\n    {code}: " in errors, code


def test_everything_about_duplicate_videos_has_plain_words():
    from siftar.dupvideo import job, store

    src = Path(job.__file__).read_text()
    ended = DUPS_JS[DUPS_JS.index("const ENDED = {") :]
    codes = set(re.findall(r'code="([a-z_]+)"', src))
    assert codes == {"no_safety_model"}
    for code in codes:
        assert f"\n    {code}: " in ended, code
    errors = APP_JS[APP_JS.index("const ERRORS = {") :]
    store_src = Path(store.__file__).read_text()
    for code in set(re.findall(r'DupRefused\("([a-z_]+)"\)', store_src)):
        assert f"\n    {code}: " in errors, code
    counts = set(re.findall(r'"((?:videos|dup|immich)_[a-z_]+)"', src)) - {"dup_videos"}
    assert len(counts) > 15
    for name in counts | set(re.findall(r'out\.counts\["([a-z_]+)"\]', store_src)):
        assert f"\n    {name}: " in APP_JS, name


def test_only_marking_and_photos_show_pictures():
    assert 'h("img"' not in DUPS_JS
    assert 'h("img"' not in PILES_JS
    assert 'h("img"' not in APP_JS
    assert ACCURACY_JS.count('h("img"') == 1 and "/picture`" in ACCURACY_JS
    assert PHOTOS_JS.count('h("img"') == 1 and "`api/photos/pictures/${n}`" in PHOTOS_JS
    for js in (AI_JS, LEAVE_JS, DANGER_JS, MAP):
        assert 'h("img"' not in js


def test_the_photos_page_leaves_nothing_behind():
    # Tags and ids stay out of the address, the tab's title and the storage.
    assert "location" not in PHOTOS_JS and "document.title" not in PHOTOS_JS
    assert set(re.findall(r"localStorage\.\w+\((\w+)", PHOTOS_JS)) == {"key"}
    assert set(re.findall(r"\b(?:on|flip)\(([A-Z]+)\)", PHOTOS_JS)) == {"BLUR", "HIDE"}
    assert '"photos"' in APP_JS.split("Photos refresh themselves.")[1].split("\n")[1]


def test_every_refused_correction_has_plain_words():
    from siftar.photos import fix

    codes = set(re.findall(r'FixRefused\("(\w+)"\)', Path(fix.__file__).read_text()))
    assert len(codes) >= 6
    for code in codes:
        assert f"\n    {code}: " in APP_JS, code
    # The page and the server agree on how many items go in one save.
    assert f"const MOST = {fix.MAX_ITEMS};" in PHOTOS_JS


def test_every_merge_problem_has_plain_words():
    # The codes a merge or split can come back with (cutoffs and agreement
    # aren't set on the page).
    from siftar.tagging.layer import CODES

    other = {"cutoff_range", "agreement_range", "learned_model"}
    block = MAP[MAP.index("const PROBLEMS = {") : MAP.index("const problem =")]
    for code in CODES - other:
        assert f"\n      {code}: " in block, code


LAYOUT = """
globalThis.window = {};
globalThis.document = { fonts: null };
await import(process.argv[1]);
const { read, layout } = window.SiftarTagMap;
const groups = ["Animal", "Scene", "Food"];
const tags = [];
for (let i = 0; i < 10000; i++) {
  const g = groups[i % 7 % 3];
  tags.push(i % 11 ? `${g}/Name ${i}` : `${g}/Kind ${i % 5}/Name ${i}`);
}
tags.sort();
const none = { models: ["one"], labels: [], items: null, together: [], pairs: [] };
const data = (merges) => ({ ...none, tags, merges });
const place = (merges) => { const t = read(data(merges)); layout(t); return t; };
const a = place([]), b = place([[3, 4], [5, 4]]);
const moved = a.filter((t, i) => t.x !== b[i].x || t.y !== b[i].y).length;
const cells = new Map();
let overlaps = 0;
for (const t of a) {
  const key = (x, y) => `${x},${y}`, x = Math.floor(t.x / 292), y = Math.floor(t.y / 88);
  for (let i = -1; i < 2; i++)
    for (let j = -1; j < 2; j++)
      for (const o of cells.get(key(x + i, y + j)) || [])
        if (Math.abs(o.x - t.x) < 291 && Math.abs(o.y - t.y) < 87) overlaps++;
  if (!cells.has(key(x, y))) cells.set(key(x, y), []);
  cells.get(key(x, y)).push(t);
}
console.log(moved, overlaps, a.filter((t) => !Number.isFinite(t.x + t.y)).length);
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node")
def test_tag_places_dont_move_or_overlap():
    got = subprocess.run(  # noqa: S603 - our own file and script
        ["node", "--input-type=module", "-e", LAYOUT, str(WEB_DIR / "tagmap.js")],
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    assert got.stdout.split() == ["0", "0", "0"]


def test_every_progress_bar_has_a_name():
    # A screen reader reads the name, so "bar(done, total)" alone isn't enough.
    for js in (APP_JS, ACCURACY_JS, AI_JS, LEAVE_JS, PILES_JS, DUPS_JS, PHOTOS_JS):
        for call in re.findall(r"(?<![\w.])bar\((?!done, total, label\))[^`\"]*[`\"]?", js):
            assert call[-1] in '`"', call


def test_message_slots_are_marked():
    # The quiet refresh keeps a button and the slot for its messages together.
    # It knows a slot by its class.
    for js in (APP_JS, ACCURACY_JS, PILES_JS, DUPS_JS, PHOTOS_JS):
        for name in set(re.findall(r"\bact\([\w.]+(?:\([^)]*\))?, (\w+),", js)):
            made = re.findall(rf"const {name} = h\(\"([\w.]+)\"", js)
            assert made and all(m.endswith(".slot") or m == "span" for m in made), name


def test_the_browser_tab_never_holds_a_name():
    # The title ends up in the browser's history, and headings can hold a tag.
    made = re.findall(r"document\.title = ([^;]+);", JS)
    assert sorted(made) == ['"Siftar"', "how + tabName()"]
    name = APP_JS.split("function tabName() {")[1].split("\n  }\n")[0]
    assert "h1" not in name and "textContent" not in name and "NAV" in name


def test_less_motion_turns_all_motion_off():
    rule = re.search(r"@media \(prefers-reduced-motion:reduce\)\{([^{]*)\{([^}]*)\}\}", CSS)
    assert rule[1].split(",") == ["*", "::before", "::after", "::backdrop"]
    assert rule[2].split(";") == ["transition:none!important", "animation:none!important"]
    # Movement started by the page goes through move(), which asks first.
    assert JS.count(".animate(") == 1
    assert "if (CALM.matches || !el.animate) return;" in MOTION


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node")
def test_refresh_keeps_what_moves_and_never_an_old_button():
    got = subprocess.run(  # noqa: S603 - our own file and script
        ["node", str(Path(__file__).parent / "refresh.mjs"), str(WEB_DIR / "motion.js")],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert got.returncode == 0, got.stderr
    assert json.loads(got.stdout) == {
        "glides": True,
        "kept": True,
        "order": "Job 8,Job 7",
        "state": True,
        "goes_on": True,
        "held": "40 90",
        "alike": True,
        "together": True,
        "elsewhere": 16,
        "reason": "shift",
        "box": True,
        "around": True,
        "unnamed": True,
        "itself": True,
        "folds": "true,false,true",
        "waits": "0,false,true,false,true,true",
        "last": "false,false,0,true,true",
    }


def test_parts_that_keep_their_buttons_say_what_those_act_on():
    # In a part with data-k, an old button stays while data-v is the same. So
    # data-v names all it acts on or quotes, also where the button looks the same.
    job = re.search(r"const jobNow = \(j\) => (.+);", APP_JS)[1]
    assert all(x in job for x in ("j.state", "j.reason", "j.updated_at"))
    assert APP_JS.count('"data-k": `job-') == APP_JS.count('"data-v": jobNow(j)') == 2
    card = APP_JS.split("function autotagCard(")[1].split('"data-k"')[0]
    quoted = set(
        re.findall(r"\bat\.(\w+)", APP_JS.split("function autotagOn(")[1].split("\n  }\n")[0])
    )
    named = card.split("const now = [")[1].split("]")[0]
    assert quoted and all(f"at.{x}" in named for x in quoted | {"on", "can_switch_on"})
    card = APP_JS.split("function autorulesCard(")[1].split('"data-k"')[0]
    quoted = set(
        re.findall(r"\bar\.(\w+)", APP_JS.split("function autorulesOn(")[1].split("\n  }\n")[0])
    )
    named = card.split("const now = [")[1].split("]")[0]
    assert all(f"ar.{x}" in named for x in quoted | {"on", "can_switch_on", "refused"})
    keyed = {"yes": set(), "no": set()}
    for line in APP_JS.splitlines():
        if at := re.search(r'"data-k": [`"](\w+)', line):
            keyed["yes" if '"data-v"' in line else "no"].add(at[1])
    assert keyed["yes"] == {"job", "steps", "uploads", "sorting", "runaway"}
    # These hold only links, and without data-v the refresh keeps no button.
    assert keyed["no"] == {"wait", "chg", "row", "day"}


def test_the_rules_list_leaves_out_no_part_of_a_rule():
    """A rule for videos only mustn't read as if it were for everything."""
    gist = APP_JS.split("function gist(")[1].split("function ruleList(")[0]
    for part, model in (("w", When), ("t", Then)):
        for field in model.model_fields:
            assert re.search(rf"\b{part}\.{field}\b", gist), field
    assert "allowTrash" in gist


def test_every_fold_on_a_refreshed_page_stays_as_you_left_it():
    # Without a name, a fold would close by itself at the next refresh.
    pages = APP_JS.split("SCREENS.settings = ")[0]
    signin = pages.index(
        "// -------------------------------------------------------------- sign-in"
    )
    after = pages.index("// The page before stays until this one is ready.")
    for m in re.finditer(r'h\("details[^\n]*', pages[:signin] + pages[after:] + ACCURACY_JS):
        if "Can't scan it?" not in m[0]:  # a dialog
            assert '"data-fold"' in m[0], m[0]


def test_opening_a_page_goes_through_its_turn():
    body = APP_JS.split("async function render(full) {")[1].split("\n  }\n")[0]
    take, done = body.index("turn.take(full)"), body.index("turn.done(t)")
    assert take < body.index("await SCREENS[p]") < done < body.index("arrive()")


def test_every_pause_says_what_happened_and_what_to_do():
    from siftar.rails import PauseReason

    def table(name):
        body = re.search(rf"const {name} = {{\n(.*?)\n  }};", APP_JS, re.S).group(1)
        return set(re.findall(r"^    (\w+): [\"`]", body, re.M))

    instead = re.search(r"function continueHelp\(j\) {\n(.*?)\n  }", APP_JS, re.S).group(1)
    # Those with a condition besides the reason need a line for the other case.
    always = set(re.findall(r'if \(j\.reason === "(\w+)"\)', instead))
    every = {r.value for r in PauseReason}
    assert every <= table("REASONS")
    assert every == table("PAUSE_HELP") | always


def test_a_pause_offers_continue_only_where_its_text_does():
    """No Continue button where the text names another way on, and the reverse."""
    table = re.search(r"const PAUSE_HELP = {\n(.*?)\n  };", APP_JS, re.S).group(1)
    help_ = dict(re.findall(r"^    (\w+): [\"`](.*)[\"`],$", table, re.M))
    itself = set(re.findall(r'"(\w+)"', re.search(r"const BY_ITSELF = (.*);", APP_JS).group(1)))
    for reason, text in help_.items():
        assert bool(re.search(r"\bcontinue\b", text, re.I)) is (reason not in itself), reason
    # A text from here takes the Continue button away (see jobCard and the plan).
    instead = re.search(r"function continueHelp\(j\) {\n(.*?)\n  }", APP_JS, re.S).group(1)
    texts = re.findall(r'"([^"]{40,})"', instead)
    assert len(texts) >= 6
    for text in texts:
        assert "new dry run" in text or "press Search again on the Rules page" in text, text
        assert "continue" not in text.lower(), text
    assert APP_JS.count("else if (!BY_ITSELF.includes(j.reason)) ac") == 2
    assert APP_JS.count("continueButton(j, run)") == 3  # those two and the function itself


def test_a_new_immich_version_is_confirmed_with_buttons_that_exist():
    assert "Test and save" not in APP_JS
    assert "press Test in Settings > Immich servers, then Accept" in APP_JS
    assert 'btn("Test", ' in APP_JS and "btn(`Accept Immich ${" in APP_JS
    # The job's own button is offered only for the same account.
    assert "if (canAccept(j)) return acceptAndContinue" in APP_JS
    assert "canAccept = (j) => !!(j.immich?.account && j.immich.tested);" in APP_JS


def test_the_side_box_does_not_say_all_clear_with_a_paused_job():
    line = next(x for x in APP_JS.splitlines() if '"All clear"' in x and "const state" in x)
    assert "st.paused_jobs?.length ?" in line
