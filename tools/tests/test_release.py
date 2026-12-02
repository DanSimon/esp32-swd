"""Release metadata checks: the package's license files are copies of the repository's."""

from pathlib import Path

import pytest

PACKAGE = Path(__file__).resolve().parents[1]
REPO = PACKAGE.parent


@pytest.mark.parametrize("name", ["LICENSE-MIT", "LICENSE-APACHE"])
def test_license_copy_matches_repository(name: str) -> None:
    assert (PACKAGE / name).read_bytes() == (REPO / name).read_bytes()
