import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest
from starlette.testclient import TestClient

from httk.serve.web.api import create_asgi_app
from httk.serve.web.engine.site_engine import SiteEngine
from httk.serve.web.model.config import SiteConfig
from httk.serve.web.templating._legacy_formatter import HttkTemplateFormatter, UnquotedText
from httk.serve.web.templating.base import TemplateRenderInput
from httk.serve.web.templating.httk_compat import HttkCompatTemplateEngine


def _make_src(tmp_path: Path) -> Path:
    src = tmp_path / "src"
    (src / "content").mkdir(parents=True)
    (src / "static").mkdir(parents=True)
    (src / "templates").mkdir(parents=True)
    return src


def test_jinja_template_wraps_rendered_content(tmp_path: Path) -> None:
    src = _make_src(tmp_path)

    (src / "templates" / "default.html.j2").write_text("<main>{{ content }}</main>", encoding="utf-8")
    (src / "templates" / "base_default.html.j2").write_text("<html><body>{{ content }}</body></html>", encoding="utf-8")

    (src / "content" / "index.md").write_text(
        """---
template: default
base_template: base_default
---

# Hello
""",
        encoding="utf-8",
    )

    engine = SiteEngine(SiteConfig.from_srcdir(src))
    result = engine.render("index")
    html = result.body.decode("utf-8")

    assert "<html><body>" in html
    assert "<main>" in html
    assert "<h1>Hello</h1>" in html


def test_template_helpers_first_value_and_listdir(tmp_path: Path) -> None:
    src = _make_src(tmp_path)

    (src / "content" / "posts").mkdir(parents=True)
    (src / "content" / "posts" / "a.md").write_text("A", encoding="utf-8")
    (src / "content" / "posts" / "b.md").write_text("B", encoding="utf-8")

    (src / "templates" / "default.html.j2").write_text(
        "{{ first_value('', 'fallback') }}|{% for p in listdir('posts', '.md') %}{{ p }};{% endfor %}",
        encoding="utf-8",
    )
    (src / "templates" / "base_default.html.j2").write_text("{{ content }}", encoding="utf-8")

    (src / "content" / "index.md").write_text("---\ntemplate: default\n---\n\nbody", encoding="utf-8")

    engine = SiteEngine(SiteConfig.from_srcdir(src))
    result = engine.render("index")
    html = result.body.decode("utf-8")

    assert html.startswith("fallback|")
    assert "posts/a.md" in html
    assert "posts/b.md" in html


def test_template_helper_pages_reads_other_page_metadata(tmp_path: Path) -> None:
    src = _make_src(tmp_path)

    (src / "templates" / "default.html.j2").write_text("{{ pages('about', 'title') }}", encoding="utf-8")
    (src / "templates" / "base_default.html.j2").write_text("{{ content }}", encoding="utf-8")

    (src / "content" / "about.md").write_text("---\ntitle: About Page\n---\n\nhello", encoding="utf-8")
    (src / "content" / "index.md").write_text("---\ntemplate: default\n---\n\nhello", encoding="utf-8")

    engine = SiteEngine(SiteConfig.from_srcdir(src))
    result = engine.render("index")

    assert result.body.decode("utf-8") == "About Page"


def test_template_resolution_rejects_parent_path_escape(tmp_path: Path) -> None:
    src = _make_src(tmp_path)
    outside = tmp_path / "outside.html.j2"
    outside.write_text("OUTSIDE", encoding="utf-8")

    (src / "templates" / "base_default.html.j2").write_text("{{ content }}", encoding="utf-8")
    (src / "content" / "index.md").write_text(
        "---\ntemplate: ../outside\nbase_template: base_default\n---\n\n# Hello",
        encoding="utf-8",
    )

    engine = SiteEngine(SiteConfig.from_srcdir(src))
    result = engine.render("index")

    html = result.body.decode("utf-8")
    assert "OUTSIDE" not in html
    assert "<h1>Hello</h1>" in html


def test_template_resolution_rejects_absolute_path(tmp_path: Path) -> None:
    src = _make_src(tmp_path)
    outside = tmp_path / "outside_abs.html.j2"
    outside.write_text("OUTSIDE-ABS", encoding="utf-8")

    (src / "templates" / "base_default.html.j2").write_text("{{ content }}", encoding="utf-8")
    (src / "content" / "index.md").write_text(
        f"---\ntemplate: {outside}\nbase_template: base_default\n---\n\n# Hello",
        encoding="utf-8",
    )

    engine = SiteEngine(SiteConfig.from_srcdir(src))
    result = engine.render("index")

    html = result.body.decode("utf-8")
    assert "OUTSIDE-ABS" not in html
    assert "<h1>Hello</h1>" in html


def test_legacy_formatter_escapes_getitem_and_getattr_values(tmp_path: Path) -> None:
    formatter = HttkTemplateFormatter()
    payload = "<script>alert('x')</script>&\""
    obj = SimpleNamespace(label=payload, raw=UnquotedText("<b>ok</b>"))
    data = {"q": payload, "raw": UnquotedText("<b>ok</b>"), "none_val": None}

    escaped = "&lt;script&gt;alert(&#x27;x&#x27;)&lt;/script&gt;&amp;&quot;"
    assert formatter.format("{data:getitem:q}", data=data) == escaped
    assert formatter.format("{data:quote:getitem:q}", data=data) == escaped
    assert formatter.format("{data:quote:getitem:raw}", data=data) == "&lt;b&gt;ok&lt;/b&gt;"
    assert formatter.format("{data:getitem:raw}", data=data) == "<b>ok</b>"
    assert formatter.format("{data:unquoted:getitem:q}", data=data) == payload
    assert formatter.format("{data:getitem:none_val}", data=data) == ""
    assert formatter.format("{data:getitem:missing}", data=data) == ""

    assert formatter.format("{obj:getattr:label}", obj=obj) == escaped
    assert formatter.format("{obj:quote:getattr:raw}", obj=obj) == "&lt;b&gt;ok&lt;/b&gt;"
    assert formatter.format("{obj:getattr:raw}", obj=obj) == "<b>ok</b>"
    assert formatter.format("{obj:unquoted:getattr:label}", obj=obj) == payload

    src = _make_src(tmp_path)
    (src / "templates" / "default.httkweb.html").write_text("<p>{query:getitem:q}</p>{content}", encoding="utf-8")
    (src / "templates" / "base_default.httkweb.html").write_text("<html>{content}</html>", encoding="utf-8")
    (src / "content" / "index.md").write_text("Hello", encoding="utf-8")
    with TestClient(create_asgi_app(src, compatibility_mode=True)) as client:
        response = client.get("/", params={"q": payload})
    assert response.status_code == 200
    assert escaped in response.text
    assert "<script>" not in response.text


def test_legacy_formatter_is_thread_safe_under_concurrent_renders(tmp_path: Path) -> None:
    formatter = HttkTemplateFormatter()
    barrier = threading.Barrier(8)

    def render_direct(worker_id: int) -> str:
        token = f"secret-{worker_id}"

        def sync_probe() -> str:
            barrier.wait(timeout=5)
            return f"probe-{worker_id}"

        template = "{flag:if::{{probe:call}}:{{query:getitem:q}}}|{items:repeat::{{item}}-{{query:getitem:q}};}"
        return formatter.format(
            template,
            flag=True,
            probe=sync_probe,
            query={"q": token},
            items=["a", "b"],
        )

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(render_direct, range(8)))

    for worker_id, output in enumerate(results):
        token = f"secret-{worker_id}"
        assert output == f"probe-{worker_id}:{token}|a-{token};b-{token};"
        for other_id in range(8):
            if other_id != worker_id:
                assert f"secret-{other_id}" not in output

    src = _make_src(tmp_path)
    (src / "templates" / "default.httkweb.html").write_text(
        "{flag:if::{{probe:call}}:{{query:getitem:q}}}",
        encoding="utf-8",
    )
    engine = HttkCompatTemplateEngine(src / "templates")
    engine_barrier = threading.Barrier(8)

    def render_engine(worker_id: int) -> str:
        def sync_probe() -> str:
            engine_barrier.wait(timeout=5)
            return f"w{worker_id}"

        return engine.render(
            TemplateRenderInput(
                content_html="",
                template_name="default",
                base_template_name=None,
                context={"flag": True, "probe": sync_probe, "query": {"q": f"tok-{worker_id}"}},
            )
        )

    with ThreadPoolExecutor(max_workers=8) as pool:
        rendered = list(pool.map(render_engine, range(8)))

    assert rendered == [f"w{i}:tok-{i}" for i in range(8)]


def test_legacy_formatter_keeps_braces_in_nested_values_literal() -> None:
    formatter = HttkTemplateFormatter()
    context = {"flag": True, "query": {"q": "{secret}"}, "secret": "LEAK", "items": ["a", "b"], "data": {"a": "A"}}

    # A single-brace nested field is substituted once; its value is never parsed as a field again.
    assert formatter.format("{flag:if::{query:getitem:q}}", **context) == "{secret}"
    assert formatter.format("{flag:if::Q={query:getitem:q}::else::none}", **context) == "Q={secret}"
    assert formatter.format("{items:repeat::{query:getitem:q};}", **context) == "{secret};{secret};"
    assert formatter.format("{data:getitem:{query:getitem:q}}", **context) == ""
    # Nested controls and separators in a value cannot re-parse it or forge a branch.
    assert formatter.format("{flag:if::{{flag:if::{query:getitem:q}}}}", **context) == "{secret}"
    assert formatter.format("{flag:if::{v}::else::NO}", v="1::else::FORGED", **context) == "1::else::FORGED"
    assert formatter.format("{flag:if-not::{v}::else::YES}", v="1::else::FORGED", **context) == "YES"
    # An eager key or call argument arrives literally, braces included.
    assert formatter.format("{data:getitem:{key}}", key="v{1}", data={"v{1}": "V"}) == "V"
    assert formatter.format("{fn:call:{key}}", key="v{1}", fn=lambda arg: f"<{arg}>") == "&lt;v{1}&gt;"
    # The author's deferred double-brace fields still resolve per iteration.
    assert formatter.format("{items:repeat::{{item}}={{query:getitem:q}};}", **context) == "a={secret};b={secret};"
    assert formatter.format("{data:getitem:{key}}", key="a", **context) == "A"
    with pytest.raises(TypeError):
        formatter.format("{0}", "positional")


def test_legacy_formatter_keeps_author_directives_from_nested_controls_parseable() -> None:
    formatter = HttkTemplateFormatter()
    # An if renders author text that the enclosing spec still reads as a directive or a deferred field.
    assert formatter.format("{title:{on:if::quote}}", title="A&B", on=True) == "A&amp;B"
    assert formatter.format("{rows:repeat::{show:if::{{{{item}}}}}}", rows=["A", "B"], show=True) == "AB"
    # ... while every value rendered inside such a spec, at any depth, stays literal.
    assert formatter.format("{rows:repeat::{show:if::{{{{item}}}}}}", rows=["{s}"], show=True, s="LEAK") == "{s}"
    assert formatter.format("{x:if::{items:repeat::{{item}}}}", x=True, items=["{s}"], s="LEAK") == "{s}"
    assert formatter.format_field("A&B", "") == "A&amp;B"
    assert formatter.format("{title:quote{suffix}}", title="A&B", suffix="") == "A&amp;B"
