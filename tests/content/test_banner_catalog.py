import pytest

from app.services.content.banner_catalog import (
    BannerCatalog,
)


@pytest.mark.parametrize(
    "raw",
    [
        b'{"enabled":true,"enabled":false}',
        b'{"x":NaN}',
        b'{"x":Infinity}',
        b"x" * (256 * 1024 + 1),
        b"\xff",
    ],
)
def test_bad_bytes_rejected(raw):
    with pytest.raises(ValueError):
        BannerCatalog.from_bytes(raw)
