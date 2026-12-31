"""Локальные ссылки EPUB: явные HTML-якоря, URL-кодирование и проверка комплекта."""
from __future__ import annotations

import html
import posixpath
import re
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit, urlunsplit

from .epubinspect import member_path

LINK_VERSION = 2


def encoded_path(path):
    return quote(path, safe='/')


class Markup(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.links = []
        self.ids = []

    def handle_starttag(self, tag, attrs):
        for key, value in attrs:
            if value is None:
                continue
            if key in ('href', 'src'):
                self.links.append((key, value))
            if key == 'id' or (tag == 'a' and key == 'name'):
                self.ids.append(value)

    handle_startendtag = handle_starttag


def prepare_html(content):
    # Pandoc drops paragraph ids. Empty spans survive its HTML reader; the AST
    # pass below turns them into raw HTML anchors before the GFM writer.
    class Prepare(HTMLParser):
        def __init__(self):
            super().__init__(convert_charrefs=False)
            self.out = []
            self.ids = []

        def handle_starttag(self, tag, attrs):
            anchors = [v for k, v in attrs if v and (k == 'id' or (tag == 'a' and k == 'name'))]
            for anchor in dict.fromkeys(anchors):
                self.ids.append(anchor)
                self.out.append('<span id="' + html.escape(anchor, quote=True) + '"></span>')
            attrs = [(k, v) for k, v in attrs if k != 'id' and not (tag == 'a' and k == 'name')]
            self.out.append('<' + tag + ''.join(' ' + k + ('' if v is None else '="' + html.escape(v, quote=True) + '"') for k, v in attrs) + '>')

        def handle_startendtag(self, tag, attrs):
            self.handle_starttag(tag, attrs)
            self.out[-1] = self.out[-1][:-1] + ' />'

        def handle_endtag(self, tag): self.out.append('</' + tag + '>')
        def handle_data(self, data): self.out.append(data)
        def handle_entityref(self, name): self.out.append('&' + name + ';')
        def handle_charref(self, name): self.out.append('&#' + name + ';')
        def handle_comment(self, data): self.out.append('<!--' + data + '-->')
        def handle_decl(self, data): self.out.append('<!' + data + '>')

    parser = Prepare()
    parser.feed(content)
    parser.close()
    return ''.join(parser.out), parser.ids


def rewrite_target(href, chapter, files):
    parsed = urlsplit(href)
    if parsed.scheme or parsed.netloc:
        return href
    # Decode exactly once in member_path, relative to the original XHTML.
    resolved = member_path(posixpath.dirname(chapter), parsed.path) if parsed.path else chapter
    if resolved not in files:
        return href  # no basename guesses: validator reports unresolved destinations
    path = encoded_path(files[resolved]) if parsed.path else ''
    return urlunsplit(('', '', path, parsed.query, quote(unquote(parsed.fragment), safe='')))


def transform_ast(ast, chapter, files):
    def walk(value):
        if isinstance(value, list):
            return [walk(v) for v in value]
        if not isinstance(value, dict):
            return value
        kind, content = value.get('t'), value.get('c')
        if kind == 'Span' and content[0][0] and not content[1]:
            return {'t': 'RawInline', 'c': ['html', '<a id="' + html.escape(content[0][0], quote=True) + '"></a>']}
        if kind == 'Link':
            content[-1][0] = rewrite_target(content[-1][0], chapter, files)
        if kind in ('RawInline', 'RawBlock') and content[0] == 'html':
            def replace(match):
                return match[1] + match[2] + html.escape(rewrite_target(html.unescape(match[3]), chapter, files), quote=True) + match[2]
            content[1] = re.sub(r'''(\b(?:href)\s*=\s*)(["'])(.*?)\2''', replace, content[1], flags=re.I | re.S)
        return {k: walk(v) for k, v in value.items()}
    return walk(ast)


def extract_links(text):
    # Ignore fenced and inline code, not HTML tags or URI autolinks.
    text = re.sub(r'(?ms)^(`{3,}|~{3,}).*?^\1[^\n]*$', '', text)
    text = re.sub(r'(`+)(?!`).*?\1', '', text)
    markup = Markup()
    markup.feed(text)
    links = list(markup.links)
    refs = {}
    for match in re.finditer(r'^ {0,3}\[([^\]]+)\]:\s*(?:<([^>]+)>|(\S+))', text, re.M):
        refs[' '.join(match[1].lower().split())] = match[2] or match[3]
    # Balanced labels/destinations, including nested parentheses and images.
    pattern = r'!?\[(?:[^\[\]\\]|\\.|\[[^\]]*\])*\]\(\s*(?:<([^>\n]*)>|((?:[^\s()\\]|\\.|\((?:[^()\\]|\\.)*\))*))(?:\s+["\'][^\n]*?["\'])?\s*\)'
    for match in re.finditer(pattern, text):
        links.append(('markdown', html.unescape(re.sub(r'\\([!"#$%&\'()*+,\-./:;<=>?@\[\]\\^_`{|}~])', r'\1', match[1] if match[1] is not None else match[2]))))
    for match in re.finditer(r'!?\[([^\]]+)\](?:\[([^\]]*)\])?(?![(:])', text):
        label = ' '.join((match[2] or match[1]).lower().split())
        if label in refs:
            links.append(('reference', refs[label]))
    for match in re.finditer(r'<((?:https?://|mailto:)[^<>\s]+)>', text):
        links.append(('autolink', match[1]))
    # Legacy converter emitted bare filenames with spaces. They are not valid
    # portable inline destinations, but must not disappear from the audit.
    for match in re.finditer(r'!?\[[^\]]*\]\(([^)\n]+)\)', text):
        raw = match[1]
        if not raw.startswith('<') and re.search(r'\s', raw) and not re.search(r'''\s+["'][^\n]*["']\s*$''', raw):
            links.append(('invalid_markdown_destination', raw))
    return links, markup.ids


def validate_bundle(directory, expected_ids=None):
    from wikicore.base.paths import is_link_or_junction, mac_metadata
    directory = Path(directory).resolve()
    documents = {}
    for p in directory.rglob('*'):
        if is_link_or_junction(p):
            raise ValueError('Ссылка в папке EPUB запрещена')
        if not mac_metadata(p.name) and p.suffix.lower() in ('.md', '.html', '.xhtml') and p.is_file():
            documents[p.resolve()] = p.read_text(encoding='utf-8')
    parsed = {p: extract_links(text) for p, text in documents.items()}
    anchors = {p: set(ids) for p, (_, ids) in parsed.items()}
    # GFM implicit heading anchors (explicit EPUB ids remain case-sensitive).
    for p, text in documents.items():
        seen = {}
        for heading in re.findall(r'^ {0,3}#{1,6}\s+(.+?)\s*#*\s*$', text, re.M):
            heading = html.unescape(re.sub(r'<[^>]*>', '', heading)).lower()
            slug = ''.join(c for c in heading if c.isalnum() or c in '_- ')
            slug = slug.replace(' ', '-')
            count = seen.get(slug, 0)
            seen[slug] = count + 1
            anchors[p].add(slug + ('-' + str(count) if count else ''))
    errors, external, checked = [], [], 0
    for p, (links, ids) in parsed.items():
        for anchor in set(ids):
            if ids.count(anchor) > 1:
                errors.append({'file': p.name, 'error': 'duplicate_anchor', 'anchor': anchor})
        for kind, href in links:
            item = {'file': p.relative_to(directory).as_posix(), 'kind': kind, 'target': href}
            try:
                url = urlsplit(href)
                if url.scheme or url.netloc:
                    external.append(item)
                    continue
                checked += 1
                if kind == 'invalid_markdown_destination':
                    raise ValueError('unescaped_markdown_destination')
                decoded = unquote(url.path)
                if '\\' in decoded or '\x00' in decoded or ':' in decoded or decoded.startswith('/'):
                    raise ValueError('path_outside_bundle')
                target = (p.parent / decoded).resolve() if decoded else p
                if not target.is_relative_to(directory):
                    raise ValueError('path_outside_bundle')
                if not target.is_file():
                    raise ValueError('missing_file')
                fragment = unquote(url.fragment)
                if fragment and fragment not in anchors.get(target, set()):
                    raise ValueError('missing_anchor')
            except ValueError as exc:
                errors.append({**item, 'error': str(exc)})
    for name, ids in (expected_ids or {}).items():
        for anchor in sorted(set(ids) - anchors.get((directory / name).resolve(), set())):
            errors.append({'file': name, 'anchor': anchor, 'error': 'lost_source_anchor'})
    return {'checked_local_links': checked, 'external_urls': len(external), 'external': external,
            'errors': errors, 'error_count': len(errors), 'integrity_checked': not errors,
            'documents': len(documents)}
