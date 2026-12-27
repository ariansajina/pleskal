import unicodedata

import pytest

from config.slugs import danish_slugify


@pytest.mark.parametrize(
    ("text", "slug"),
    [
        ("Den grimme ælling på Nørrebro", "den-grimme-aelling-paa-noerrebro"),
        ("ÆØÅ", "aeoeaa"),
        (unicodedata.normalize("NFD", "Tårnby"), "taarnby"),
        ("Café Müller", "cafe-muller"),
        ("---", ""),
    ],
)
def test_danish_slugify(text, slug):
    assert danish_slugify(text) == slug
