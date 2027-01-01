"""Build the public Pages artifact in a fresh directory.

The public origin is configurable with ``SITE_URL``. The default is the
currently served GitHub Pages project URL; a custom domain can be activated
without changing page sources by setting the repository variable ``SITE_URL``.
"""
from html import escape, unescape
from pathlib import Path
from urllib.parse import urlparse
import json
import os
import re
import shutil

from markdown_it import MarkdownIt

DEFAULT_SITE_URL = "https://aunttwister.github.io/simple-lcp"
SOCIAL_TITLE = "LCP"
DESCRIPTION_LIMIT = 155


def _site_url(value=None):
    return (value or os.environ.get("SITE_URL") or DEFAULT_SITE_URL).rstrip("/")


def _item_url(site_url, filename=""):
    if filename in ("", "index.html"):
        return f"{site_url}/"
    return f"{site_url}/{filename}"


def _plain_text(rendered_html):
    text = re.sub(r"<[^>]+>", " ", rendered_html)
    text = unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def _description_from_body(body, md):
    text = _plain_text(md.render(body))
    if not text:
        return ""
    if len(text) <= DESCRIPTION_LIMIT:
        return text
    return text[: DESCRIPTION_LIMIT - 1].rsplit(" ", 1)[0] + "…"


def _front_matter(text):
    if not text.startswith("---\n"):
        return {}, text
    end = text.find("\n---\n", 4)
    if end == -1:
        return {}, text
    data = {}
    for line in text[4:end].splitlines():
        if ":" in line:
            key, value = line.split(":", 1)
            data[key.strip().lower()] = value.strip().strip('"').strip("'")
    return data, text[end + 5 :]


def _parse_article(path, section, md):
    meta, text = _front_matter(path.read_text().strip())
    title_line, _, body = text.partition("\n")
    if not re.fullmatch("[a-z0-9_-]+", path.stem) or not title_line.startswith("# ") or not title_line[2:].strip():
        raise ValueError(f"{path}: use a lowercase slug and start with # Title")
    title = title_line[2:].strip()
    description = meta.get("description") or _description_from_body(body, md)
    if not description:
        raise ValueError(f"{path}: article needs a non-empty description")
    published = meta.get("date", "")
    if section == "blog" and not published:
        match = re.match(r"(\d{4}-\d{2}-\d{2})-", path.stem)
        if match:
            published = match.group(1)
    return title, description, body, published


def _strip_existing_seo(html):
    patterns = (
        r'<link\b[^>]*\brel="canonical"[^>]*>\s*',
        r'<meta\b[^>]*\bname="description"[^>]*>\s*',
        r'<meta\b[^>]*\bproperty="og:[^"]*"[^>]*>\s*',
        r'<meta\b[^>]*\bname="twitter:[^"]*"[^>]*>\s*',
    )
    for pattern in patterns:
        html = re.sub(pattern, "", html, flags=re.IGNORECASE)
    return html


def _seo_head(*, title, description, canonical, og_type, jsonld, published_time=None):
    tags = [
        '<meta name="robots" content="index, follow, max-image-preview:large">',
        f'<meta name="description" content="{escape(description, quote=True)}">',
        f'<link rel="canonical" href="{escape(canonical, quote=True)}">',
        f'<meta property="og:type" content="{og_type}">',
        f'<meta property="og:title" content="{escape(title, quote=True)}">',
        f'<meta property="og:description" content="{escape(description, quote=True)}">',
        f'<meta property="og:url" content="{escape(canonical, quote=True)}">',
        f'<meta property="og:site_name" content="{SOCIAL_TITLE}">',
        f'<meta name="twitter:card" content="summary">',
        f'<meta name="twitter:title" content="{escape(title, quote=True)}">',
        f'<meta name="twitter:description" content="{escape(description, quote=True)}">',
    ]
    if published_time:
        tags.append(f'<meta property="article:published_time" content="{escape(published_time, quote=True)}">')
    if jsonld:
        payload = json.dumps(jsonld, ensure_ascii=False).replace("</", "<\\/")
        tags.append(f'<script type="application/ld+json">{payload}</script>')
    return "\n".join(tags)


def _inject_seo(html, *, title, description, canonical, og_type, jsonld, published_time=None):
    html = _strip_existing_seo(html)
    block = _seo_head(
        title=title,
        description=description,
        canonical=canonical,
        og_type=og_type,
        jsonld=jsonld,
        published_time=published_time,
    )
    if "</head>" not in html:
        raise ValueError("page has no </head>")
    return html.replace("</head>", block + "\n</head>", 1)


def _extract_title_description(html):
    title = re.search(r"<title>(.*?)</title>", html, re.DOTALL | re.IGNORECASE)
    description = re.search(
        r'<meta\s+name="description"\s+content="([^"]*)"',
        html,
        re.IGNORECASE,
    )
    return (
        unescape(title.group(1).strip()) if title else "LCP",
        unescape(description.group(1).strip()) if description else "LCP documentation",
    )


def _article_jsonld(*, article_type, title, description, url, section, published, site_url):
    data = {
        "@context": "https://schema.org",
        "@type": article_type,
        "headline": title,
        "description": description,
        "url": url,
        "isPartOf": {"@type": "WebSite", "name": "LCP", "url": _item_url(site_url)},
        "articleSection": section,
    }
    if published:
        data["datePublished"] = published
    return data


def _write_robots(out, site_url):
    allow = "\n\n".join(
        f"User-agent: {agent}\nAllow: /"
        for agent in (
            "*",
            "Googlebot",
            "Bingbot",
            "OAI-SearchBot",
            "GPTBot",
            "ClaudeBot",
            "Claude-SearchBot",
            "Claude-User",
        )
    )
    (out / "robots.txt").write_text(
        allow + f"\n\nSitemap: {_item_url(site_url, 'sitemap.xml')}\n"
    )


def _write_sitemap(out, site_url, urls):
    entries = []
    for filename, lastmod in urls:
        loc = _item_url(site_url, filename)
        lastmod_tag = f"<lastmod>{escape(lastmod)}</lastmod>" if lastmod else ""
        entries.append(f"  <url><loc>{escape(loc)}</loc>{lastmod_tag}</url>")
    (out / "sitemap.xml").write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        + "\n".join(entries)
        + "\n</urlset>\n"
    )


def _write_llms(out, site_url, articles):
    lines = [
        "# LCP",
        "",
        "> LCP is a self-hosted LLM control plane for routing, spend controls, tool policy, and inference audit.",
        "",
        "## Documentation",
        f"- [Docs hub]({_item_url(site_url, 'docs.html')})",
    ]
    for filename, title in articles["docs"]:
        lines.append(f"- [{title}]({_item_url(site_url, filename)})")
    lines.append("")
    lines.append("## Engineering blog")
    lines.append(f"- [Blog hub]({_item_url(site_url, 'blog.html')})")
    for filename, title in articles["blog"]:
        lines.append(f"- [{title}]({_item_url(site_url, filename)})")
    lines.append("")
    (out / "llms.txt").write_text("\n".join(lines))


def build_site(root=".", out="_site", site_url=None):
    root = Path(root)
    out = Path(out)
    site_url = _site_url(site_url)
    if out.exists():
        shutil.rmtree(out)
    out.mkdir(parents=True)

    landing = root / "landing"
    for folder in ("fonts", "screenshots"):
        shutil.copytree(landing / folder, out / folder)
    for name in ("main.js", "styles.css", "reading.css", "favicon.svg"):
        shutil.copyfile(landing / name, out / name)

    base_path = urlparse(site_url).path
    base_path = "/" + base_path.strip("/") + "/" if base_path.strip("/") else "/"
    (out / "404.html").write_text(
        (landing / "404.html").read_text().replace("/welcome/", base_path)
    )

    md = MarkdownIt("commonmark", {"html": False}).enable("table")
    home = (landing / "index.html").read_text()
    home_title, home_description = _extract_title_description(home)
    home = _inject_seo(
        home,
        title=home_title,
        description=home_description,
        canonical=_item_url(site_url),
        og_type="website",
        jsonld={
            "@context": "https://schema.org",
            "@type": "WebSite",
            "name": "LCP",
            "url": _item_url(site_url),
            "description": home_description,
        },
    )
    (out / "index.html").write_text(home)

    articles = {"docs": [], "blog": []}
    sitemap_urls = [("", ""), ("docs.html", ""), ("blog.html", "")]
    seen_titles = set()
    for section in ("docs", "blog"):
        hub = section + ".html"
        page = (landing / hub).read_text()
        hub_title, hub_description = _extract_title_description(page)
        links = []
        for path in sorted((root / "content" / section).glob("*.md"), reverse=section == "blog"):
            title, description, body, published = _parse_article(path, section, md)
            if title in seen_titles:
                raise ValueError(f"{path}: duplicate article title: {title}")
            seen_titles.add(title)
            name = f"{section}-{path.stem}.html"
            links.append(f'<li><a href="{name}">{escape(title)}</a></li>')
            articles[section].append((name, title))
            sitemap_urls.append((name, published))
            article = (
                f'<main class="reader-main reader-single" id="{section}-main">'
                f'<a href="{hub}">← {section.title()}</a><h1>{escape(title)}</h1>'
                f"{md.render(body)}</main>"
            )
            head = page.split("</header>", 1)[0]
            footer = "<footer" + page.split("<footer", 1)[1]
            article_html = head + "</header>" + article + footer
            url = _item_url(site_url, name)
            article_html = re.sub(
                r"<title>.*?</title>",
                lambda _: f"<title>{escape(title)} · LCP</title>",
                article_html,
                count=1,
                flags=re.DOTALL,
            )
            article_html = _inject_seo(
                article_html,
                title=title,
                description=description,
                canonical=url,
                og_type="article",
                published_time=published or None,
                jsonld=_article_jsonld(
                    article_type="BlogPosting" if section == "blog" else "TechArticle",
                    title=title,
                    description=description,
                    url=url,
                    section=section,
                    published=published or None,
                    site_url=site_url,
                ),
            )
            (out / name).write_text(article_html)
        if links:
            lead = page.index("</p>", page.index('<p class="lead">')) + 4
            page = page[:lead] + "<ul>" + "".join(links) + "</ul>" + page[lead:]
        page = _inject_seo(
            page,
            title=hub_title,
            description=hub_description,
            canonical=_item_url(site_url, hub),
            og_type="website",
            jsonld={
                "@context": "https://schema.org",
                "@type": "CollectionPage",
                "name": hub_title,
                "url": _item_url(site_url, hub),
            },
        )
        (out / hub).write_text(page)

    _write_robots(out, site_url)
    _write_sitemap(out, site_url, sitemap_urls)
    _write_llms(out, site_url, articles)


if __name__ == "__main__":
    build_site()
