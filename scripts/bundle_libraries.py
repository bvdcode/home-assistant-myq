"""Bundle pinned library sources for local development and HACS releases."""

import argparse
import re
import shutil
import subprocess
import tomllib
from pathlib import Path
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]
VENDOR = ROOT / "custom_components" / "myq" / "_vendor"


def checkout(directory: Path, name: str, revision: str, local: Path | None) -> None:
    """Check out the package and its license at the requested commit."""
    if not name.isidentifier() or not re.fullmatch(r"[0-9a-f]{40}", revision):
        raise ValueError(f"Invalid library pin for {name}")

    source = f"https://github.com/bvdcode/{name}.git"
    if local is not None:
        source = str((local / name).resolve(strict=True))

    git = ["git", "-C", str(directory)]
    subprocess.run(
        [*git, "fetch", "--quiet", "--depth=1", "--no-tags", source, revision],
        check=True,
    )
    subprocess.run([*git, "checkout", revision, "--", f"src/{name}", "LICENSE"], check=True)
    package = directory / "src" / name
    license_file = directory / "LICENSE"
    if (
        package.parent.is_symlink()
        or package.is_symlink()
        or license_file.is_symlink()
        or any(path.is_symlink() for path in package.rglob("*"))
    ):
        raise ValueError("Bundled libraries must not contain symbolic links")
    license_file.replace(package / "LICENSE")


def main() -> None:
    """Replace the generated package tree after fetching all pinned revisions."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--local", type=Path, help="Directory containing local library repositories"
    )
    args = parser.parse_args()
    with (ROOT / "pyproject.toml").open("rb") as config:
        libraries = tomllib.load(config)["tool"]["myq"]["libraries"]
    with TemporaryDirectory(dir=ROOT) as temporary:
        directory = Path(temporary)
        subprocess.run(["git", "init", "--quiet", directory], check=True)
        for name, revision in libraries.items():
            checkout(directory, name, revision, args.local)

        packages = directory / "src"
        (packages / "__init__.py").touch()
        if VENDOR.exists():
            shutil.rmtree(VENDOR)
        packages.replace(VENDOR)


if __name__ == "__main__":
    main()
