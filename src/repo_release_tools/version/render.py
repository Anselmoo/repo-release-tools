"""Spell one version in the format that each release artifact expects.

The same release has several names: an MCP Registry ``server.json`` and an npm
package use SemVer, PyPI uses the canonical PEP 440 form and a container image
uses a tag, which must not contain ``+``. These renderers turn any spelling that
:class:`~repo_release_tools.version.semver.Version` reads into the one a field
needs. A version that it cannot read, such as the zero-padded calendar version
``2026.05.15``, has only one spelling and stays as it is.
"""

from __future__ import annotations

from repo_release_tools.version.semver import Version


def render_semver(version: str) -> str:
    """Return the SemVer spelling of *version*: ``1.2.0rc1`` becomes ``1.2.0-rc.1``.

    SemVer has no post release, so ``1.2.0.post1`` keeps its PEP 440 spelling.
    """
    try:
        return str(Version.parse(version))
    except ValueError:
        return version


def render_pep440(version: str) -> str:
    """Return the canonical PEP 440 spelling of *version*: ``1.2.0-rc.1`` becomes ``1.2.0rc1``.

    The SemVer reading comes first. A label without a PEP 440 counterpart there,
    such as ``-dev.4``, gets a second chance as a loose PEP 440 spelling.

    Raises:
        RuntimeError: When neither reading has a PEP 440 spelling (``1.2.0-nightly``),
            because PyPI can never hold such a version.
    """
    try:
        parsed = Version.parse(version)
    except ValueError:
        return version
    try:
        return parsed.to_pep440()
    except ValueError:
        pass
    try:
        return Version.parse(version, spelling="pep440").to_pep440()
    except ValueError:
        raise RuntimeError(
            f"Version {version!r} has no PEP 440 spelling, so PyPI cannot hold it. "
            "Use alpha, beta, rc or dev as the pre-release label."
        ) from None


def render_tag_version(version: str, spelling: str | None) -> str:
    """Return *version* as a release tag spells it.

    Args:
        version: Version in any spelling.
        spelling: ``semver``, ``pep440`` or ``None`` to leave it as it is.

    Raises:
        RuntimeError: As :func:`render_pep440` does.
    """
    if spelling == "pep440":
        return render_pep440(version)
    return render_semver(version) if spelling == "semver" else version


def render_oci_tag(version: str) -> str:
    """Return *version* as an image tag: its SemVer spelling with ``-`` instead of ``+``.

    ``docker/metadata-action`` replaces the ``+`` in the same way.
    """
    return render_semver(version).replace("+", "-")
