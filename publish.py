"""Build the public Pages artifact in a fresh directory."""
from html import escape
from pathlib import Path
import re
import shutil

from markdown_it import MarkdownIt

landing = Path('landing')
out = Path('_site')
out.mkdir()
for folder in ('fonts', 'screenshots'):
    shutil.copytree(landing / folder, out / folder)
for name in ('index.html', 'main.js', 'styles.css', 'reading.css', 'favicon.svg'):
    shutil.copyfile(landing / name, out / name)
(out / '404.html').write_text((landing / '404.html').read_text().replace('/welcome/', '/simple-lcp/'))
md = MarkdownIt('commonmark', {'html': False}).enable('table')
for section in ('docs', 'blog'):
    hub = section + '.html'
    page = (landing / hub).read_text()
    links = []
    header = page.split('</header>', 1)[0]
    footer = '<footer' + page.split('<footer', 1)[1]
    for path in sorted((Path('content') / section).glob('*.md'), reverse=section == 'blog'):
        title, _, body = path.read_text().strip().partition('\n')
        if not re.fullmatch('[a-z0-9_-]+', path.stem) or not title.startswith('# ') or not title[2:].strip():
            raise ValueError(f'{path}: use a lowercase slug and start with # Title')
        title = escape(title[2:].strip())
        name = f'{section}-{path.stem}.html'
        links.append(f'<li><a href="{name}">{title}</a></li>')
        head = re.sub(r'<title>.*?</title>', lambda _: f'<title>{title} · LCP</title>', header)
        article = f'<main class="reader-main reader-single" id="{section}-main"><a href="{hub}">← {section.title()}</a><h1>{title}</h1>{md.render(body)}</main>'
        (out / name).write_text(head + '</header>' + article + footer)
    if links:
        lead = page.index('</p>', page.index('<p class="lead">')) + 4
        page = page[:lead] + '<ul>' + ''.join(links) + '</ul>' + page[lead:]
    (out / hub).write_text(page)
