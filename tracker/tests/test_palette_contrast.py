"""Text on the primary colour (--on-primary) must stay readable in every palette.

Buttons, active tabs and dialogs paint `background: var(--primary); color:
var(--on-primary)` (and hover swaps in --primary-hover). This resolves both
tokens per palette and theme the way the cascade does (palette light block >
palette block > base.css light > base.css :root) and checks WCAG AA, 4.5:1.
"""
import re
from pathlib import Path

import pytest

STATIC = Path(__file__).resolve().parents[1] / 'static' / 'tracker'
TOKENS = ('--primary', '--primary-hover', '--on-primary')


def _props(block):
    return dict(re.findall(r'(--(?:primary|primary-hover|on-primary))\s*:\s*(#[0-9a-fA-F]{6})\b', block))


def _lum(hex_):
    rgb = [int(hex_[i:i + 2], 16) / 255 for i in (1, 3, 5)]
    rgb = [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in rgb]
    return 0.2126 * rgb[0] + 0.7152 * rgb[1] + 0.0722 * rgb[2]


def _contrast(a, b):
    la, lb = sorted((_lum(a), _lum(b)), reverse=True)
    return (la + 0.05) / (lb + 0.05)


def _cases():
    base = (STATIC / 'base.css').read_text()
    root = _props(re.search(r':root\s*\{(.*?)\n\s*\}', base, re.S).group(1))
    light = {**root, **_props(re.search(r'\[data-theme="light"\]\s*\{(.*?)\n\s*\}', base, re.S).group(1))}
    yield 'field-dark', root
    yield 'field-light', light
    for css in sorted((STATIC / 'styles' / 'palettes').glob('*.css')):
        text = css.read_text()
        m = re.search(r'&\[data-theme="light"\]\s*\{(.*?)\}', text, re.S)
        top = _props(text[:m.start()] if m else text)
        yield f'{css.stem}-dark', {**root, **top}
        yield f'{css.stem}-light', {**light, **top, **(_props(m.group(1)) if m else {})}


@pytest.mark.parametrize('name,tokens', list(_cases()), ids=lambda v: v if isinstance(v, str) else '')
def test_on_primary_contrast(name, tokens):
    assert all(t in tokens for t in TOKENS), f'{name}: missing one of {TOKENS}'
    ink = tokens['--on-primary']
    for bg in ('--primary', '--primary-hover'):
        ratio = _contrast(ink, tokens[bg])
        assert ratio >= 4.5, f'{name}: --on-primary {ink} on {bg} {tokens[bg]} is {ratio:.2f}:1'
