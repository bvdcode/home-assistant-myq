"""Checks for the library sources included in the integration archive."""

from pathlib import Path
from unittest.mock import patch

import pytest

from scripts.bundle_libraries import checkout


def test_linked_package_cannot_overwrite_external_license(tmp_path: Path) -> None:
    work = tmp_path / "checkout"
    (work / "src").mkdir(parents=True)
    (work / "LICENSE").write_text("library")
    (work / "src" / "myqcloud").symlink_to(tmp_path, target_is_directory=True)
    external = tmp_path / "LICENSE"
    external.write_text("original")

    with (
        patch("scripts.bundle_libraries.subprocess.run"),
        pytest.raises(ValueError, match="symbolic"),
    ):
        checkout(work, "myqcloud", "a" * 40, None)

    assert external.read_text() == "original"


@pytest.mark.parametrize("link", ["LICENSE", "src/myqcloud/module.py"])
def test_bundler_rejects_linked_files(tmp_path: Path, link: str) -> None:
    (tmp_path / "src" / "myqcloud").mkdir(parents=True)
    if link != "LICENSE":
        (tmp_path / "LICENSE").write_text("library")
    (tmp_path / link).symlink_to(tmp_path / "other")

    with (
        patch("scripts.bundle_libraries.subprocess.run"),
        pytest.raises(ValueError, match="symbolic"),
    ):
        checkout(tmp_path, "myqcloud", "a" * 40, None)
