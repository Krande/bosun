"""The README's pinned-install command names the current release.

semantic-release rewrites that line in each release commit through a
``version_variables`` entry in deputy.toml. These tests catch the two ways that
can go wrong: the pin drifting from ``project.version``, and a README edit that
leaves the declaration matching nothing (or more than the one line).
"""

from __future__ import annotations

import pathlib
import re
import tomllib

ROOT = pathlib.Path(__file__).resolve().parent.parent


def _project_version() -> str:
    with (ROOT / "pyproject.toml").open("rb") as fh:
        return tomllib.load(fh)["project"]["version"]


def _readme() -> str:
    return (ROOT / "README.md").read_text(encoding="utf-8")


def _readme_declaration() -> str:
    """The ``variable`` half of deputy.toml's README.md version_variables entry."""
    with (ROOT / "deputy.toml").open("rb") as fh:
        decls = tomllib.load(fh)["release"]["version_variables"]
    [variable] = [d.split(":", 1)[1] for d in decls if d.split(":", 1)[0] == "README.md"]
    return variable


def _semantic_release_pattern(variable: str) -> re.Pattern[str]:
    """The search pattern python-semantic-release 8.5.1 builds for a variable.

    Mirrors semantic_release/cli/config.py (the SEMVER part is abbreviated; the
    README declaration comments the whole tail out anyway).
    """
    semver = r"\d+\.\d+\.\d+"
    search_text = rf"(?x){variable}\s*(:=|[:=])\s*(?P<quote>['\"])(?P<version>{semver})(?P=quote)"
    return re.compile(search_text, flags=re.MULTILINE)


def test_pinned_tag_is_the_current_release():
    tags = re.findall(r"--tag v(\S+)", _readme())
    assert tags == [_project_version()]


def test_release_declaration_matches_exactly_the_pinned_tag():
    matches = list(_semantic_release_pattern(_readme_declaration()).finditer(_readme()))
    assert len(matches) == 1
    assert matches[0].group("version") == _project_version()
    assert matches[0].group(0).startswith("--tag v")
