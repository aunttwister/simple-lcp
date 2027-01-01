"""SEO and publishing checks for the static Pages build."""
import importlib.util
import shutil
from pathlib import Path

import pytest


REPO = Path(__file__).resolve().parent.parent


def load_publish():
    spec = importlib.util.spec_from_file_location("site_publish", REPO / "publish.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture()
def built_site(tmp_path):
    pub = load_publish()
    root = tmp_path / "repo"
    shutil.copytree(REPO / "landing", root / "landing")
    shutil.copytree(REPO / "content", root / "content")
    out = tmp_path / "_site"
    pub.build_site(root=root, out=out, site_url="https://example.test/lcp")
    return out


def test_emits_canonical_sitemap_robots_and_llms(built_site):
    assert (built_site / "robots.txt").is_file()
    assert (built_site / "sitemap.xml").is_file()
    assert (built_site / "llms.txt").is_file()
    robots = (built_site / "robots.txt").read_text()
    assert "OAI-SearchBot" in robots
    assert "Claude-SearchBot" in robots
    assert "Googlebot" in robots
    assert "Sitemap: https://example.test/lcp/sitemap.xml" in robots
    sitemap = (built_site / "sitemap.xml").read_text()
    assert "https://example.test/lcp/" in sitemap
    assert "https://example.test/lcp/docs-installation.html" in sitemap
    assert "https://example.test/lcp/blog-2026-12-29-lossless-routing.html" in sitemap


def test_pages_have_canonical_and_social_metadata(built_site):
    home = (built_site / "index.html").read_text()
    assert '<link rel="canonical" href="https://example.test/lcp/">' in home
    assert "https://lcp.curcic.cc/" not in home
    docs = (built_site / "docs.html").read_text()
    assert '<link rel="canonical" href="https://example.test/lcp/docs.html">' in docs
    assert 'property="og:title"' in docs
    assert 'name="twitter:card"' in docs
    blog = (built_site / "blog.html").read_text()
    assert '<link rel="canonical" href="https://example.test/lcp/blog.html">' in blog


def test_article_pages_have_article_metadata(built_site):
    page = (built_site / "blog-2026-12-29-lossless-routing.html").read_text()
    assert '<link rel="canonical" href="https://example.test/lcp/blog-2026-12-29-lossless-routing.html">' in page
    assert 'name="description"' in page
    assert 'property="article:published_time" content="2026-12-29"' in page
    assert '"@type": "BlogPosting"' in page
    assert 'property="og:type" content="article"' in page
    docs = (built_site / "docs-installation.html").read_text()
    assert '"@type": "TechArticle"' in docs
    assert 'https://example.test/lcp/docs-installation.html' in docs


def test_publish_rejects_missing_title(tmp_path):
    pub = load_publish()
    root = tmp_path / "repo"
    shutil.copytree(REPO / "landing", root / "landing")
    (root / "content" / "docs").mkdir(parents=True)
    (root / "content" / "docs" / "bad.md").write_text("No heading\n")
    with pytest.raises(ValueError, match="start with # Title"):
        pub.build_site(root=root, out=tmp_path / "_site", site_url="https://example.test/lcp")
