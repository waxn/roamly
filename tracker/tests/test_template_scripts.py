"""Template structure checks that need no database.

base.html renders ``{% block content %}`` before it loads MapLibre and
base.js (``{% block map_js %}``, then base.js, then ``{% block extra_js %}``).
An inline script inside the content block that touches those globals at load
time runs before they exist: the adventure editor shipped that way and opened
with an empty story and a blank map. Page scripts that use them belong in
``{% block extra_js %}``.

Django's ``{# ... #}`` comment is single-line only. Spread over two lines it is
not a comment at all and renders as visible text, which is how a note about
OpenSky credits ended up on the admin panel's Flight data tab.
"""
import re
from pathlib import Path

TEMPLATES = Path(__file__).resolve().parents[1] / 'templates'

LATE_GLOBALS = re.compile(
    r'\b(maplibregl|roamlyRawFetch|roamlyFetch|RoamlyPin|RoamlyUnits|escHtml|roamlyToastFailure)\b'
)
INLINE_SCRIPT = re.compile(r'<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>', re.S)


def _content_block(src):
    """The body of {% block content %}, following nested blocks to its own endblock."""
    start = re.search(r'{%\s*block\s+content\s*%}', src)
    if not start:
        return ''
    depth, pos = 1, start.end()
    tag = re.compile(r'{%\s*(block\s+\w+|endblock(?:\s+\w+)?)\s*%}')
    for m in tag.finditer(src, pos):
        depth += 1 if m.group(1).startswith('block') else -1
        if depth == 0:
            return src[pos:m.start()]
    return src[pos:]


def _child_templates():
    for path in sorted(TEMPLATES.rglob('*.html')):
        src = path.read_text()
        if re.search(r'{%\s*extends\s+[\'"]tracker/base\.html[\'"]', src):
            yield path, src


def test_content_block_scripts_do_not_need_base_js_at_load():
    offenders = []
    for path, src in _child_templates():
        for script in INLINE_SCRIPT.findall(_content_block(src)):
            if LATE_GLOBALS.search(script) and 'DOMContentLoaded' not in script:
                offenders.append(str(path.relative_to(TEMPLATES)))
    assert not offenders, (
        'These pages run an inline script inside {% block content %} that uses '
        'base.js or MapLibre, which load after it. Move the script into '
        '{% block extra_js %}: ' + ', '.join(sorted(set(offenders)))
    )


def test_no_multiline_hash_comments_in_rendered_output():
    """A {# opened without its #} on the same line renders as text."""
    offenders = []
    for path in sorted(TEMPLATES.rglob('*.html')):
        src = path.read_text()
        is_child = re.search(r'{%\s*extends\s', src) is not None
        for n, line in enumerate(src.splitlines(), 1):
            if '{#' not in line or '#}' in line[line.index('{#'):]:
                continue
            if is_child:
                # Text outside every block of a child template is discarded, so a
                # broken comment there is harmless. Only flag it inside a block.
                before = '\n'.join(src.splitlines()[:n - 1])
                opened = len(re.findall(r'{%\s*block\s', before))
                closed = len(re.findall(r'{%\s*endblock', before))
                if opened == closed:
                    continue
            offenders.append(f'{path.relative_to(TEMPLATES)}:{n}')
    assert not offenders, (
        '{# #} comments must open and close on one line (use {% comment %} for '
        'more): ' + ', '.join(offenders)
    )
