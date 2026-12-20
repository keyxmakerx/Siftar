"""Static checks on the web page: it stays self-contained and text-only."""

from __future__ import annotations

import re

from siftar.api.app import WEB_DIR

JS = (WEB_DIR / "app.js").read_text()
HTML = (WEB_DIR / "index.html").read_text()
CSS = (WEB_DIR / "app.css").read_text()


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
        urls = re.findall(r"https?://[^\s\"')]+", text)
        # The SVG namespace, and the example Immich address shown as placeholder
        # and help text on the servers screen (text, never fetched).
        allowed = (
            "http://www.w3.org/2000/svg",
            "http://immich-server:2283",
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
