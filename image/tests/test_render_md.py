"""Tests for Markdown rendering and XSS sanitization, against the real render_md()."""

import time
from html.parser import HTMLParser

import pytest
from modules.knowledge.router import _SWALLOWING_TAGS, render_md


class _Collector(HTMLParser):
    def __init__(self):
        super().__init__()
        self.tags = set()
        self.attrs = []

    def handle_starttag(self, tag, attrs):
        self.tags.add(tag)
        self.attrs += [(name, value or "") for name, value in attrs]


# ── XSS sanitization ───────────────────────────────────────────────────────


class TestXSS:
    def test_script_tag_stripped(self):
        result = render_md("<script>alert('xss')</script>")
        assert "<script>" not in result
        assert "</script>" not in result

    def test_inline_event_handler_stripped(self):
        result = render_md('<img src="x" onerror="alert(1)">')
        assert "onerror" not in result

    def test_javascript_href_stripped(self):
        result = render_md("[click](javascript:alert(1))")
        assert "javascript:" not in result

    def test_style_tag_stripped(self):
        result = render_md("<style>body{display:none}</style>")
        assert "<style>" not in result

    def test_iframe_stripped(self):
        result = render_md('<iframe src="https://evil.com"></iframe>')
        assert "<iframe" not in result

    @pytest.mark.parametrize(
        "html",
        [
            '<a href="data:text/html,<script>alert(1)</script>">x</a>',
            '<a href="vbscript:alert(1)">x</a>',
            '<a href="java&#10;script:alert(1)">x</a>',
            '<img src="data:image/svg+xml,<svg onload=alert(1)>">',
            '<a href="https://example.com" onclick="alert(1)" style="position:fixed">x</a>',
            '<svg><a xlink:href="javascript:alert(1)">x</a></svg>',
            "<math><mtext><table><mglyph><style><img src=x onerror=alert(1)></style></mglyph></table></mtext></math>",
            '<object data="https://evil.com"></object><embed src="https://evil.com">',
            '<base href="https://evil.com"><meta http-equiv="refresh" content="0"><link rel="stylesheet" href="x">',
            '<input type="text" onfocus="alert(1)" formaction="https://evil.com" style="position:fixed">',
            '<p style="position:fixed" onclick="alert(1)">x</p>',
            '<form action="https://evil.com"><button formaction="https://evil.com">x</button></form>',
        ],
    )
    def test_only_harmless_markup_survives(self, html):
        """Parsed like a browser would: no active tag, attribute or URL is left."""
        found = _Collector()
        found.feed(render_md(html))
        assert found.tags <= {"p", "a", "img", "input", "table"}
        assert {name for name, _ in found.attrs} <= {"href", "src", "type"}
        assert not [v for a, v in found.attrs if a in ("href", "src") and not v.startswith("https://") and v != "x"]

    def test_no_attributes_beyond_the_allowed_list(self):
        """nh3 allows "lang" and "title" everywhere unless told otherwise."""
        assert render_md('<p lang="de" title="t">x</p>') == "<p>x</p>"

    def test_text_of_removed_tags_stays_visible(self):
        """Nothing a user wrote may vanish: only the tag goes, the text stays."""
        result = render_md("before <script>let a = 1</script> <style>b {}</style> <u>after</u>")
        assert "let a = 1" in result
        assert "b {}" in result
        assert "after" in result
        assert "kept" in render_md('<script data-x="a<b">kept</script>')

    @pytest.mark.parametrize(
        "tag",
        "iframe noembed noframes noscript plaintext script style template textarea title xmp".split(),
    )
    def test_mentioning_a_tag_does_not_swallow_the_rest(self, tag):
        """Writing about HTML without backticks must not hide or garble the entry."""
        for written in (f"<{tag}>", f"<{tag.upper()} id='a'>", f"<{tag}>inner</{tag}>"):
            result = render_md(f"Use {written} here.\n\nNext **paragraph**")
            assert "here." in result
            assert "<p>Next <strong>paragraph</strong></p>" in result
            assert ("inner" in result) == ("inner" in written)

    def test_many_unclosed_tags_stay_fast(self):
        """The pattern runs on untrusted text: linear (milliseconds), not quadratic (seconds)."""
        start = time.monotonic()
        _SWALLOWING_TAGS.sub("", "<script " * 20000)
        assert time.monotonic() - start < 1


# ── Normal Markdown output ──────────────────────────────────────────────────


class TestMarkdown:
    def test_heading(self):
        assert "<h1>" in render_md("# Hello")

    def test_bold(self):
        assert "<strong>" in render_md("**bold**")

    def test_italic(self):
        assert "<em>" in render_md("*italic*")

    def test_code_block(self):
        result = render_md("```python\nprint('hi')\n```")
        assert "<code" in result

    def test_link_allowed(self):
        result = render_md("[example](https://example.com)")
        assert 'href="https://example.com"' in result

    def test_table_rendered(self):
        md = "| A | B |\n|---|---|\n| 1 | 2 |"
        result = render_md(md)
        assert "<table>" in result

    def test_plain_text_passthrough(self):
        result = render_md("just some text")
        assert "just some text" in result

    def test_empty_string(self):
        result = render_md("")
        assert result == ""

    def test_every_markdown_element_is_kept(self):
        """The allowed list is written by hand; a forgotten tag would lose formatting silently."""
        found = _Collector()
        found.feed(
            render_md(
                "# 1\n\n## 2\n\n### 3\n\n#### 4\n\n##### 5\n\n###### 6\n\nline\nbreak **b** *i*\n\n---\n\n"
                "> quote\n\n- item\n\ntext\n\n1. item\n\n```\ncode\n```\n\n| A |\n|---|\n| 1 |\n\n"
                "![x](/a.png) [l](/b)\n\n"
                "<b>b</b> <i>i</i> <s>s</s> <del>d</del> <sup>u</sup> <sub>l</sub> <abbr>a</abbr> <acronym>a</acronym>"
            )
        )
        expected = "h1 h2 h3 h4 h5 h6 p br strong em hr blockquote ul ol li pre code table thead tbody tr th td img a"
        assert found.tags == {*expected.split(), *"b i s del sup sub abbr acronym".split()}

    def test_link_types(self):
        """Internal services are often plain http; other schemes were never clickable."""
        assert 'href="http://nas:5000"' in render_md("[x](http://nas:5000)")
        for target in ("ftp://a/b", "magnet:?x", "ssh://a", "file:///etc/passwd"):
            assert "href" not in render_md(f"[x]({target})")

    def test_relative_and_mail_links_allowed(self):
        """Links to other entries and mail addresses are used in real entries."""
        result = render_md("[entry](/knowledge/a/b) [mail](mailto:a@example.com) ![img](/files/a.png)")
        assert 'href="/knowledge/a/b"' in result
        assert 'href="mailto:a@example.com"' in result
        assert 'src="/files/a.png"' in result

    def test_markup_the_editor_produces_is_kept(self):
        """Attributes entries depend on: code language, cell alignment in HTML tables, checkboxes, tooltips."""
        result = render_md(
            "```python\nx = 1\n```\n\n"
            '<table><tr><td align="center">c</td></tr></table>\n\n'
            '<input type="checkbox" checked disabled> <abbr title="long">s</abbr> <del>old</del> '
            '<img src="/a.png" alt="alt" title="tip" width="10" height="20">'
        )
        assert '<code class="language-python">' in result
        assert '<td align="center">' in result
        assert 'type="checkbox"' in result and "checked" in result and "disabled" in result
        assert '<abbr title="long">' in result
        assert "<del>old</del>" in result
        for attribute in ('alt="alt"', 'title="tip"', 'width="10"', 'height="20"'):
            assert attribute in result
