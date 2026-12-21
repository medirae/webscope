"""Smoke test for webscope. Run from the folder that contains the `webscope/` package:

    python smoke_test.py          # prints PASS/FAIL per check, exit code 1 if anything failed
    pytest smoke_test.py          # also works (functions are named test_*)

Uses a throwaway temp directory; never touches your real database.
"""

import os
import subprocess
import sys
import tempfile
import traceback
from pathlib import Path

from sqlmodel import Session, col, func, select

from src import katana, ops, urls
from src.errors import AlreadyExists, NotFound, ValidationError
from src.models import Link, Page, Resource, ResourceSource, Website, init_db

TMP = Path(tempfile.mkdtemp(prefix="webscope-smoke-"))
ENGINE = init_db(TMP / "test.db")


def count(session: Session, model: type) -> int:
    return session.exec(select(func.count()).select_from(model)).one()


# ---------------------------------------------------------------- urls / katana (pure functions)


def test_url_normalization():
    assert urls.normalize_url("HTTP://Ex.com:80/a/../b?z=1&a=2#f") == "http://ex.com/b?a=2&z=1"
    assert urls.normalize_url("../up", base="https://x.org/a/b/c") == "https://x.org/a/up"
    assert urls.clean_root_url("docs.example.com/guide") == "https://docs.example.com/guide/"
    assert urls.url_extension("https://x.com/a/b.PDF?x=1") == "pdf"


def test_url_rejects_junk():
    for bad in ("mailto:a@b.c", "javascript:void(0)", "", "ftp://x.org/a"):
        try:
            urls.normalize_url(bad)
        except ValidationError:
            continue
        raise AssertionError(f"accepted bad url {bad!r}")


def test_katana_flags():
    parsed = katana.parse_tokens(["-depth", "8", "-jc", "-cos", "a", "-cos=b", "-rl=5"])
    assert parsed == {"-d": "8", "-jc": True, "-cos": "a,b", "-rl": "5"}, parsed
    try:
        katana.parse_tokens(["-o", "x"])  # managed by webscope
    except ValidationError:
        pass
    else:
        raise AssertionError("managed flag was accepted")
    plan = katana.build_command(binary="katana", root_url="https://x.org/", crawl_dir=Path("/c/x"), layers=[{"-rl": False}, {"-d": "9"}])
    assert "-rl" not in plan.argv and plan.argv[plan.argv.index("-d") + 1] == "9", plan.argv


# ---------------------------------------------------------------- database layer


def test_websites():
    with ops.session_scope(ENGINE) as s:
        site = ops.add_website(s, "Docs-Site", "docs.example.com/guide", subdomains=["API.example.com", "docs.example.com"])
        assert site.name == "docs-site"
        assert site.root_url == "https://docs.example.com/guide/"
        assert site.subdomains == ["api.example.com"], site.subdomains  # root host removed, lowercased
        assert "www.docs.example.com" in site.hosts  # www twin counts as internal
        for args in (("x/y", "a.com"), ("ok", "not a url")):
            try:
                ops.add_website(s, *args)
            except ValidationError:
                pass
            else:
                raise AssertionError(f"accepted bad website {args}")
        try:
            ops.add_website(s, "docs-site", "other.org")
        except AlreadyExists:
            pass
        else:
            raise AssertionError("duplicate name accepted")
        try:
            ops.get_website(s, "nope")
        except NotFound:
            pass
        else:
            raise AssertionError("missing website did not raise NotFound")
        ops.delete_website(s, "docs-site")


def test_pages_links_resources_and_cascade():
    with ops.session_scope(ENGINE) as s:
        site = ops.add_website(s, "ingest-demo", "docs.example.com/guide", subdomains=["api.example.com"])

        # upsert keeps the page id stable and only overwrites what you pass
        p1 = ops.upsert_page(s, site, "https://docs.example.com/guide/a?b=2&a=1#x", html_path="x/1.txt", http_response={"status": 200})
        p2 = ops.upsert_page(s, site, "https://docs.example.com/guide/a?b=2&a=1#x", html_path="x/2.txt")
        assert p1.id == p2.id and p2.html_path == "x/2.txt" and p2.http_response == {"status": 200}
        assert p2.url == "https://docs.example.com/guide/a?a=1&b=2"

        extracted = {
            "link": [
                {"text": " Home \n", "url": "/guide/", "class": ["a", "b"], "rel": ["nofollow"]},
                {"url": "mailto:a@b.c"},  # skipped
                {"url": "#"},  # skipped
                {"url": "https://other.org/x.pdf", "text": "pdf"},
                {"url": "/static/app.css"},
            ],
            "breadcrumb_link": [{"url": "../", "text": "up"}],
            "canonical": [{"url": "/guide/a", "rel": "canonical"}],
            "toc_link": [{"url": "#sec", "id": "t1"}],
        }
        result = ops.ingest_extracted(s, p2, extracted)
        assert (result.links, result.skipped, result.resources) == (6, 2, 2), result

        # idempotent: ingesting again replaces instead of duplicating
        ops.ingest_extracted(s, p2, extracted)
        assert count(s, Link) == 6 and count(s, Resource) == 2 and count(s, ResourceSource) == 2

        home = s.exec(select(Link).where(col(Link.role) == "link", col(Link.href_raw) == "/guide/")).one()
        assert home.text == "Home" and home.css_class == "a b" and home.rel == "nofollow" and home.is_internal
        assert ops.link_role_counts(s, site) == {"link": 3, "breadcrumb_link": 1, "canonical": 1, "toc_link": 1}
        assert ops.website_counts(s)[site.pk] == {"pages": 1, "links": 6, "resources": 2}

        # bad structs are rejected loudly
        for bad in ({"nope": []}, {"link": [{"url": "/a", "bogus": 1}]}):
            try:
                ops.ingest_extracted(s, p2, bad)
            except ValidationError:
                pass
            else:
                raise AssertionError(f"accepted {bad}")

        # changing the internal host set re-flags existing links
        ops.update_website(s, site, subdomains=["api.example.com", "other.org"])
        pdf = s.exec(select(Link).where(col(Link.target_url) == "https://other.org/x.pdf")).one()
        s.refresh(pdf)
        assert pdf.is_internal

        # katana args + crawled flag
        ops.set_katana_args(s, site, {"-depth": 9, "-rl": False})
        assert site.katana_args == {"-d": "9", "-rl": False}
        ops.mark_crawled(s, "ingest-demo")
        assert site.crawled and site.crawled_at is not None

        # direct ORM use is normalized by the before_flush hook; garbage is refused
        link = Link(website_id=site.pk, source_page_id=p2.pk, role="link", target_url="HTTPS://A.com:443/z#f", text=" a  b ")
        s.add(link)
        s.flush()
        assert (link.target_url, link.target_host, link.text) == ("https://a.com/z", "a.com", "a b")
        bad = Link(website_id=site.pk, source_page_id=p2.pk, role="nope", target_url="https://a.com")
        s.add(bad)
        try:
            s.flush()
        except ValidationError:
            s.expunge(bad)
        else:
            raise AssertionError("invalid role reached the database")

        # deleting a page / website cascades to everything underneath
        ops.delete_page(s, p2)
        assert count(s, Link) == 0 and count(s, ResourceSource) == 0
        ops.delete_website(s, site)
        assert count(s, Website) == 0 and count(s, Page) == 0 and count(s, Resource) == 0


def test_rollback_on_error():
    try:
        with ops.session_scope(ENGINE) as s:
            ops.add_website(s, "temp-site", "temp.example.org")
            raise RuntimeError("boom")
    except RuntimeError:
        pass
    with Session(ENGINE) as s:
        assert s.exec(select(Website).where(col(Website.name) == "temp-site")).first() is None


# ---------------------------------------------------------------- CLI (runs the real command in a subprocess)


def test_cli():
    env = {**os.environ, "HOME": str(TMP / "home"), "WEBSCOPE_DATA_DIR": str(TMP / "cli-data")}
    env.pop("WEBSCOPE_DB", None)
    root = str(Path(__file__).resolve().parent)

    def run(*args: str, expect: int = 0) -> str:
        proc = subprocess.run(["webscope", *args], capture_output=True, text=True, env=env, cwd=root)
        assert proc.returncode == expect, f"{args}: exit {proc.returncode}\n{proc.stdout}\n{proc.stderr}"
        return proc.stdout + proc.stderr

    run("init")
    assert "docs" in run("add", "docs", "docs.python.org", "-s", "www.python.org")
    assert "already exists" in run("add", "docs", "x.org", expect=1)
    assert "docs.python.org" in run("list")
    out = run("crawl", "docs", "--dry-run", "--", "-d", "8", "-jc")
    assert "-d 8" in out and "-jc" in out and "-u https://docs.python.org/" in out, out
    assert "managed by webscope" in run("crawl", "docs", "--dry-run", "--", "-o", "x", expect=1)
    assert "katana_bin" in run("config")
    assert "compdef" in run("completion", "zsh")
    run("rm", "docs", "-y")
    assert "no such website" in run("rm", "docs", "-y", expect=1)


# ---------------------------------------------------------------- runner

if __name__ == "__main__":
    tests = [(name, fn) for name, fn in sorted(globals().items()) if name.startswith("test_") and callable(fn)]
    failed = 0
    for name, fn in tests:
        try:
            fn()
        except Exception:
            failed += 1
            print(f"FAIL  {name}")
            traceback.print_exc()
        else:
            print(f"PASS  {name}")
    print(f"\n{len(tests) - failed}/{len(tests)} passed")
    sys.exit(1 if failed else 0)