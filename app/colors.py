"""Readable versions of the accent colour picked in Settings (pure functions, no Flask).

The accent is used as is for lines and large titles. Where it carries small text (buttons, links, pills) it is
darkened in OKLCH: only the lightness changes, so the hue stays the studio's. Results are hex because email
apps don't understand oklch().
"""
import math
import re

AA = 4.5                                # WCAG AA for normal text
PAGE = "#f5f5f7"                        # --bg in style.css, the darkest surface links sit on


def _linear(hex_):
    return [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4
            for c in (int(hex_[i:i + 2], 16) / 255 for i in (1, 3, 5))]


def contrast(a, b):
    """WCAG 2 contrast ratio between two #rrggbb colours."""
    x, y = sorted((0.2126 * r + 0.7152 * g + 0.0722 * b_ for r, g, b_ in map(_linear, (a, b))), reverse=True)
    return (x + 0.05) / (y + 0.05)


def to_oklch(hex_):
    r, g, b = _linear(hex_)
    l_ = (0.4122214708 * r + 0.5363325363 * g + 0.0514459929 * b) ** (1 / 3)
    m_ = (0.2119034982 * r + 0.6806995451 * g + 0.1073969566 * b) ** (1 / 3)
    s_ = (0.0883024619 * r + 0.2817188376 * g + 0.6299787005 * b) ** (1 / 3)
    a_ = 1.9779984951 * l_ - 2.4285922050 * m_ + 0.4505937099 * s_
    b_ = 0.0259040371 * l_ + 0.7827717662 * m_ - 0.8086757660 * s_
    return 0.2104542553 * l_ + 0.7936177850 * m_ - 0.0040720468 * s_, math.hypot(a_, b_), math.atan2(b_, a_)


def from_oklch(light, chroma, hue):
    """#rrggbb; chroma is lowered just enough to be displayable."""
    while True:
        a, b = chroma * math.cos(hue), chroma * math.sin(hue)
        l_ = (light + 0.3963377774 * a + 0.2158037573 * b) ** 3
        m_ = (light - 0.1055613458 * a - 0.0638541728 * b) ** 3
        s_ = (light - 0.0894841775 * a - 1.2914855480 * b) ** 3
        rgb = (4.0767416621 * l_ - 3.3077115913 * m_ + 0.2309699292 * s_,
               -1.2684380046 * l_ + 2.6097574011 * m_ - 0.3413193965 * s_,
               -0.0041960863 * l_ - 0.7034186147 * m_ + 1.7076147010 * s_)
        if chroma <= 0 or all(-1e-4 <= c <= 1 + 1e-4 for c in rgb):
            break
        chroma = max(0.0, chroma - 0.002)
    out = [min(1.0, max(0.0, c)) for c in rgb]
    out = [12.92 * c if c <= 0.0031308 else 1.055 * c ** (1 / 2.4) - 0.055 for c in out]
    return "#" + "".join(f"{round(c * 255):02x}" for c in out)


def darken_for(hex_, background, ratio=AA):
    """hex_ itself if it reads well on background, otherwise the same hue made just dark enough."""
    light, chroma, hue = to_oklch(hex_)
    out = hex_.lower()
    while contrast(out, background) < ratio and light > 0:
        light -= 0.005
        out = from_oklch(max(light, 0), chroma, hue)
    return out


def readable_accent(accent):
    """Safe for white text on it and for links on the page background."""
    if not re.fullmatch(r"#[0-9a-fA-F]{6}", accent or ""):
        accent = "#df620c"
    return darken_for(accent, PAGE)
