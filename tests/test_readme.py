"""The README's pinned-install command names the current release.

semantic-release rewrites that line in each release commit through the
``README.md`` entry of ``[release].version_variables`` in deputy.toml. These
tests catch the two ways that can go wrong: the pin drifting from
``project.version``, and a README edit that leaves the declaration matching
nothing, or more than the one assignment.
"""

from __future__ import annotations

import pathlib
import re
import tomllib

ROOT = pathlib.Path(__file__).resolve().parent.parent

# semantic_release.const.SEMVER_REGEX in python-semantic-release 8.5.1, the
# version deputy pins. Copied verbatim, newlines included: the declaration below
# is expanded exactly as semantic-release expands it.
SEMVER = r"""
    (?P<major>0|[1-9]\d*)
    \.
    (?P<minor>0|[1-9]\d*)
    \.
    (?P<patch>0|[1-9]\d*)
    (?:-(?P<prerelease>(?:0|[1-9]\d*|\d*[a-zA-Z-][0-9a-zA-Z-]*)(?:\.(?:0|[1-9]\d*|\d*[a-zA-Z-][0-9a-zA-Z-]*))*))?
    (?:\+(?P<buildmetadata>[0-9a-zA-Z-]+(?:\.[0-9a-zA-Z-]+)*))?
    """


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
    """The search pattern semantic_release/cli/config.py (8.5.1) builds."""
    search_text = rf"(?x){variable}\s*(:=|[:=])\s*(?P<quote>['\"])(?P<version>{SEMVER})(?P=quote)"
    return re.compile(search_text, flags=re.MULTILINE)


def test_pinned_tag_is_the_current_release():
    [line] = [ln for ln in _readme().splitlines() if "pixi global install" in ln and "--tag" in ln]
    assert f'$bosun_version = "{_project_version()}"' in line
    assert line.endswith('--tag "v$bosun_version"')


def test_release_declaration_matches_exactly_the_pinned_tag():
    matches = list(_semantic_release_pattern(_readme_declaration()).finditer(_readme()))
    assert len(matches) == 1
    assert matches[0].group("version") == _project_version()
