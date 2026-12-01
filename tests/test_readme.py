"""The README's pinned-install command names the current release.

semantic-release rewrites that line in each release commit through the
``README.md`` entry of ``[release].version_variables`` in deputy.toml. These
tests catch the two ways that can go wrong: the pin drifting from
``project.version``, and a README edit that leaves the declaration matching
nothing, or more than the one command.
"""

from __future__ import annotations

import pathlib
import re
import tomllib

ROOT = pathlib.Path(__file__).resolve().parent.parent

# semantic_release.const.SEMVER_REGEX in python-semantic-release 10.7.0, the
# version deputy pins. Copied verbatim, newlines included, so the declaration
# below is expanded exactly as semantic-release expands it.
SEMVER = r"""
    (?P<major>0|[1-9]\d*)
    \.
    (?P<minor>0|[1-9]\d*)
    \.
    (?P<patch>0|[1-9]\d*)
    (?:-(?P<prerelease>(?:0|[1-9]\d*|\d*[a-zA-Z-][0-9a-zA-Z-]*)(?:\.(?:0|[1-9]\d*|\d*[a-zA-Z-][0-9a-zA-Z-]*))*))?
    (?:\+(?P<buildmetadata>[0-9a-zA-Z-]+(?:\.[0-9a-zA-Z-]+)*))?
    """

# deputy's default tag_format; bosun does not override it.
TAG_FORMAT = "v{version}"


def _project_version() -> str:
    with (ROOT / "pyproject.toml").open("rb") as fh:
        return tomllib.load(fh)["project"]["version"]


def _readme() -> str:
    return (ROOT / "README.md").read_text(encoding="utf-8")


def _readme_declaration() -> tuple[str, str]:
    """``(variable, stamp type)`` of deputy.toml's README.md version_variables entry."""
    with (ROOT / "deputy.toml").open("rb") as fh:
        decls = tomllib.load(fh)["release"]["version_variables"]
    [(variable, stamp)] = [
        (parts[1], parts[2] if len(parts) > 2 else "nf")
        for parts in (d.split(":", 2) for d in decls)
        if parts[0] == "README.md"
    ]
    return variable, stamp


def _semantic_release_pattern(variable: str, stamp: str) -> re.Pattern[str]:
    """The search pattern PatternVersionDeclaration.from_string_definition (10.7.0) builds."""
    value = f"(?P<version>{SEMVER})"
    if stamp == "tf":
        head, _, tail = TAG_FORMAT.partition("{version}")
        value = f"(?P<version>{re.escape(head)}{SEMVER}{re.escape(tail)})"
    search_text = (
        f"""(?x)(?P<quote1>['"])?(?<![\\w.-]){re.escape(variable)}(?P=quote1)?"""
        r"(?:\s{0,8}:\s{0,8}[^\s=:][^=:=]{0,100})?"
        r"\s{0,8}(:=|==|[:=@ ])\s{0,8}"
        f"""(?P<quote2>['"])?{value}(?P=quote2)?"""
    )
    return re.compile(search_text, flags=re.MULTILINE)


def test_pinned_tag_is_the_current_release():
    tags = re.findall(r"--tag (\S+)", _readme())
    assert tags == [TAG_FORMAT.format(version=_project_version())]


def test_release_declaration_matches_exactly_the_pinned_tag():
    variable, stamp = _readme_declaration()
    assert stamp == "tf"
    matches = list(_semantic_release_pattern(variable, stamp).finditer(_readme()))
    assert len(matches) == 1
    assert matches[0].group("version") == TAG_FORMAT.format(version=_project_version())
