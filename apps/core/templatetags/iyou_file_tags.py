"""Template filters for rendering iyou_file zero-knowledge transfer cards.

A share link looks like ``https://file.iyou.me/d/<sha256>#<dek>``. The
``#<dek>`` fragment is the client-side decryption key: it must stay inside the
card's ``href`` (so "Open & Decrypt" works) and never appear in visible card
text or public Nostr tags.
"""

import re

from django import template
from django.utils.html import escape
from django.utils.safestring import mark_safe

register = template.Library()

IYOU_FILE_ORIGINS = (
    "file.iyou.me",
    "127.0.0.1:8033",
    "localhost:8033",
)

IYOU_FILE_SHARE_RE = re.compile(
    r"https?://(?:" + "|".join(re.escape(origin) for origin in IYOU_FILE_ORIGINS) + r")"
    r"/d/(?P<sha256>[0-9a-fA-F]{64})/?(?P<fragment>#[A-Za-z0-9._~+/=:%-]+)"
)

KEYHOLE_FLOPPY_SVG = (
    '<svg class="w-5 h-5" viewBox="0 0 24 24" fill="none" stroke="currentColor" '
    'stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
    '<path d="M5 3h11l5 5v11a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2z"/>'
    '<path d="M7 3v5h8V3"/>'
    '<circle cx="12" cy="14.5" r="4.25"/>'
    '<circle cx="12" cy="13.7" r="1.1" fill="currentColor" stroke="none"/>'
    '<path d="M11.3 14.5l-.4 2.1h2.2l-.4-2.1" fill="currentColor" stroke="none"/>'
    "</svg>"
)


def _render_card(match):
    share_url = match.group(0)
    sha256 = match.group("sha256").lower()
    short_sha = f"{sha256[:12]}\u2026{sha256[-6:]}"
    host_label = re.sub(r"^https?://", "", share_url).split("/d/")[0]
    return (
        '<div class="my-2 rounded-xl border border-cyan-500/40 bg-slate-50 dark:bg-slate-900/95 '
        'text-slate-900 dark:text-slate-100 p-3 shadow-sm max-w-sm" '
        f'data-role="iyou-file-card" data-sha256="{escape(sha256)}">'
        '<div class="flex items-start gap-2.5">'
        '<div class="w-9 h-9 rounded-lg bg-cyan-500/15 border border-cyan-500/30 text-cyan-600 '
        'dark:text-cyan-400 flex items-center justify-center shrink-0" aria-hidden="true">'
        f"{KEYHOLE_FLOPPY_SVG}</div>"
        '<div class="min-w-0 flex-1">'
        '<div class="flex flex-wrap items-center gap-1.5">'
        '<span class="text-xs font-semibold text-slate-900 dark:text-slate-100">'
        'Encrypted File Transfer (<span class="font-mono">iyou_file</span>)</span>'
        '<span class="inline-flex items-center px-1.5 py-0.5 rounded-full text-[10px] font-mono '
        'font-semibold bg-cyan-500/15 text-cyan-700 dark:text-cyan-300 border border-cyan-500/30">'
        "Zero-Knowledge E2EE</span>"
        "</div>"
        f'<div class="text-[11px] font-mono text-cyan-700 dark:text-cyan-400 truncate">{escape(host_label)}</div>'
        f'<div class="text-[10px] font-mono text-slate-500 dark:text-slate-400 truncate mt-0.5">SHA-256 {escape(short_sha)}</div>'
        "</div></div>"
        f'<a href="{escape(share_url)}" target="_blank" rel="noopener noreferrer" '
        'data-role="iyou-file-open-btn" class="mt-2.5 inline-flex items-center justify-center '
        'gap-1.5 w-full px-3 py-1.5 rounded-lg bg-cyan-600 hover:bg-cyan-500 text-white text-xs '
        'font-semibold transition shadow-sm no-underline">'
        '<span aria-hidden="true">\U0001f513</span><span>Open &amp; Decrypt</span>'
        "</a></div>"
    )


@register.filter(name="iyou_file_cards")
def iyou_file_cards(value):
    """Replace iyou_file share URLs with zero-knowledge transfer cards.

    Returns the input untouched when no share link is present so existing
    rendering/escaping semantics for every other note stay identical.
    """
    text = "" if value is None else str(value)
    if not IYOU_FILE_SHARE_RE.search(text):
        return value

    parts = []
    last_index = 0
    for match in IYOU_FILE_SHARE_RE.finditer(text):
        parts.append(escape(text[last_index:match.start()]))
        parts.append(_render_card(match))
        last_index = match.end()
    parts.append(escape(text[last_index:]))
    return mark_safe("".join(parts))
