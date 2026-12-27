"""Slugs that keep Danish letters readable."""

import unicodedata

from django.utils.text import slugify

# slugify() drops æ and ø outright and turns å into a, so spell them out the
# usual Danish way first.
_DANISH = str.maketrans(
    {"æ": "ae", "ø": "oe", "å": "aa", "Æ": "Ae", "Ø": "Oe", "Å": "Aa"}
)


def danish_slugify(text) -> str:
    """slugify(), with æ/ø/å written as ae/oe/aa."""
    # NFC first: "å" may arrive as "a" plus a combining ring.
    return slugify(unicodedata.normalize("NFC", str(text)).translate(_DANISH))
