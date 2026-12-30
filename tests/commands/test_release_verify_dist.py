"""Tests for ``rrt release verify-dist``: the version inside each built file."""

from __future__ import annotations

import gzip
import io
import json
import os
import tarfile
import zipfile
from pathlib import Path

import pytest

from repo_release_tools import cli
from repo_release_tools.commands import release_verify_dist
from repo_release_tools.commands.release_verify_dist import (
    IMAGE_VERSION_LABEL,
    VerifyDistResult,
    verify_dist,
)
from repo_release_tools.config import RrtConfig, load_config, load_or_autodetect_config

_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> RrtConfig:
    """A repository at 1.1.0rc1 with an empty ``dist``."""
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nversion = "1.1.0rc1"\n', encoding="utf-8"
    )
    (tmp_path / ".rrt.toml").write_text(
        '[[tool.rrt.version_targets]]\npath = "pyproject.toml"\nkind = "pep621"\n',
        encoding="utf-8",
    )
    (tmp_path / "dist").mkdir()
    monkeypatch.chdir(tmp_path)
    return load_config(tmp_path)


def _zip(path: Path, *members: tuple[str, str], method: int = zipfile.ZIP_DEFLATED) -> Path:
    with zipfile.ZipFile(path, "w", method) as archive:
        for name, text in members:
            archive.writestr(name, text)
    return path


def _wheel(folder: Path, version: str, name: str = "demo-9.9.9-py3-none-any.whl") -> Path:
    text = f"Metadata-Version: 2.4\nName: demo\nVersion: {version}\n\nVersion: 0.0.0\n"
    return _zip(
        folder / name,
        ("demo/METADATA", "Version: 0.0.0\n"),
        ("demo-9.9.9.dist-info/METADATA", text),
        ("demo-9.9.9.dist-info/licenses/METADATA", "Version: 0.0.0\n"),
    )


def _sdist(folder: Path, *members: tuple[str, str], name: str = "demo-9.9.9.tar.gz") -> Path:
    path = folder / name
    with tarfile.open(path, "w:gz") as archive:
        directory = tarfile.TarInfo("demo/PKG-INFO")
        directory.type = tarfile.DIRTYPE
        archive.addfile(directory)
        for member, text in members:
            info = tarfile.TarInfo(member)
            info.size = len(text.encode())
            archive.addfile(info, io.BytesIO(text.encode()))
    return path


def _bundle(folder: Path, version: object) -> Path:
    document = {"manifest_version": "0.4", "version": version}
    return _zip(folder / "demo.mcpb", ("manifest.json", json.dumps(document)))


def _image(path: Path, version: str | None, key: str = "Config") -> Path:
    labels = None if version is None else {IMAGE_VERSION_LABEL: version}
    path.write_text(json.dumps([{key: {"Labels": labels}}]), encoding="utf-8")
    return path


def _states(result: VerifyDistResult) -> dict[str, tuple[str, str | None, str | None]]:
    return {item.path: (item.status, item.found, item.expected) for item in result.artifacts}


def _run(argv: list[str]) -> int:
    args = cli.build_parser().parse_args(["release", "verify-dist", *argv])
    return args.handler(args)


# -- agreement ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("tag", "python", "bundle", "image"),
    [
        ("v1.1.0", "1.1.0", "1.1.0", "1.1.0"),
        ("v1.1.0-rc.1", "1.1.0rc1", "1.1.0-rc.1", "1.1.0-rc.1"),
        ("v1.1.0rc1", "1.1.0rc1", "1.1.0rc1", "1.1.0rc1"),
        ("v1.1.0.post1", "1.1.0.post1", "1.1.0.post1", "1.1.0.post1"),
        ("v1.1.0.dev3", "1.1.0.dev3", "1.1.0-0.dev.3", "1.1.0.dev3"),
        ("v2026.05.15", "2026.5.15", "2026.05.15", "2026.05.15"),
    ],
)
def test_every_file_agrees_with_the_tag(
    tmp_path: Path, repo: RrtConfig, tag: str, python: str, bundle: str, image: str
) -> None:
    dist = tmp_path / "dist"
    _wheel(dist, python)
    _sdist(dist, ("demo/PKG-INFO", f"Name: demo\nVersion: {python}\n"))
    _bundle(dist, bundle)
    _image(tmp_path / "image.json", image)
    result = verify_dist(repo, base=tmp_path, tag=tag, image_config="image.json")
    assert result.ok, result
    assert (result.directory, result.tag, result.error) == ("dist", tag, None)
    assert [(item.path, item.kind, item.status, item.found) for item in result.artifacts] == [
        ("dist/demo-9.9.9-py3-none-any.whl", "wheel", "ok", python),
        ("dist/demo-9.9.9.tar.gz", "sdist", "ok", python),
        ("dist/demo.mcpb", "mcpb", "ok", bundle),
        ("image.json", "image", "ok", image),
    ]


def test_the_expected_bundle_version_is_semver_without_an_mcpb_target(
    tmp_path: Path, repo: RrtConfig
) -> None:
    _bundle(tmp_path / "dist", "1.0.0")
    result = verify_dist(repo, base=tmp_path)
    assert _states(result) == {"dist/demo.mcpb": ("mismatch", "1.0.0", "1.1.0-rc.1")}
    assert not result.ok


def test_an_image_may_carry_the_tag_spelling_of_build_metadata(tmp_path: Path) -> None:
    config = _npm_repo(tmp_path)
    for label, ok in (("1.1.0+b.5", True), ("1.1.0-b.5", True), ("1.1.0", False)):
        _image(tmp_path / "image.json", label)
        result = verify_dist(config, base=tmp_path, tag="v1.1.0+b.5", image_config="image.json")
        assert (result.ok, result.directory) == (ok, None)


def _npm_repo(root: Path) -> RrtConfig:
    (root / "package.json").write_text('{"name": "demo", "version": "1.1.0"}', encoding="utf-8")
    (root / ".rrt.toml").write_text(
        '[[tool.rrt.version_targets]]\npath = "package.json"\nkind = "package_json"\n',
        encoding="utf-8",
    )
    return load_config(root)


def test_one_wrong_file_fails_the_run(tmp_path: Path, repo: RrtConfig) -> None:
    dist = tmp_path / "dist"
    _wheel(dist, "1.1.0rc1")
    _sdist(dist, ("demo/PKG-INFO", "Version: 1.0.0\n"))
    result = verify_dist(repo, base=tmp_path)
    assert not result.ok
    assert _states(result) == {
        "dist/demo-9.9.9-py3-none-any.whl": ("ok", "1.1.0rc1", "1.1.0rc1"),
        "dist/demo-9.9.9.tar.gz": ("mismatch", "1.0.0", "1.1.0rc1"),
    }


# -- files without a version --------------------------------------------------


def test_unreadable_wheels(tmp_path: Path, repo: RrtConfig) -> None:
    dist = tmp_path / "dist"
    (dist / "a.whl").write_bytes(b"no zip")
    _zip(dist / "b.whl", ("demo/METADATA", "Version: 1.1.0rc1\n"))
    meta = ("x.dist-info/METADATA", "Version: 1.1.0rc1\n")
    _zip(dist / "c.whl", meta, ("y.dist-info/METADATA", meta[1]))
    _zip(dist / "d.whl", (meta[0], "Version: 1.1.0rc1\nVersion: 1.0.0\n"))
    _zip(dist / "e.whl", (meta[0], "Version:\n"))
    _zip(dist / "f.whl", meta, method=zipfile.ZIP_BZIP2)
    broken = bytearray(_zip(dist / "g.whl", meta, method=zipfile.ZIP_STORED).read_bytes())
    broken[broken.index(b"1.1.0rc1")] = ord("9")
    (dist / "g.whl").write_bytes(broken)
    result = verify_dist(repo, base=tmp_path)
    assert not result.ok
    assert {item.status for item in result.artifacts} == {"unreadable"}
    messages = [item.message for item in result.artifacts]
    for message, part in zip(
        messages,
        ("not a zip", "found 0", "found 2", "one version", "one version", "compression", "CRC"),
        strict=True,
    ):
        assert part in message


def test_unreadable_sdists(tmp_path: Path, repo: RrtConfig) -> None:
    dist = tmp_path / "dist"
    (dist / "a.tar.gz").write_bytes(b"no gzip")
    good = ("demo/PKG-INFO", "Version: 1.1.0rc1\n")
    whole = _sdist(dist, good, name="b.tar.gz").read_bytes()
    (dist / "b.tar.gz").write_bytes(whole[: len(whole) // 2])
    _sdist(dist, ("PKG-INFO", good[1]), ("demo/x.egg-info/PKG-INFO", good[1]), name="c.tar.gz")
    (dist / "d.tar.gz").write_bytes(gzip.compress(b"no tar" * 200))
    result = verify_dist(repo, base=tmp_path)
    assert [item.status for item in result.artifacts] == ["unreadable"] * 4
    assert "no PKG-INFO" in result.artifacts[2].message


def test_an_sdist_may_name_its_members_with_a_dot(tmp_path: Path, repo: RrtConfig) -> None:
    _sdist(tmp_path / "dist", ("./demo/PKG-INFO", "Version: 1.1.0rc1\n"))
    assert verify_dist(repo, base=tmp_path).ok


@pytest.mark.parametrize("version", [None, 1, ""])
def test_a_bundle_without_version(tmp_path: Path, repo: RrtConfig, version: object) -> None:
    _bundle(tmp_path / "dist", version)
    [item] = verify_dist(repo, base=tmp_path).artifacts
    assert (item.status, item.found) == ("unreadable", None)


def test_a_bundle_that_is_no_object(tmp_path: Path, repo: RrtConfig) -> None:
    _zip(tmp_path / "dist" / "a.mcpb", ("manifest.json", "[]"))
    _zip(tmp_path / "dist" / "b.mcpb", ("manifest.json", "{"))
    _zip(tmp_path / "dist" / "c.mcpb", ("sub/manifest.json", '{"version": "1.1.0rc1"}'))
    result = verify_dist(repo, base=tmp_path)
    assert [item.status for item in result.artifacts] == ["unreadable"] * 3


def test_sizes_are_limited(
    tmp_path: Path, repo: RrtConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    dist = tmp_path / "dist"
    text = "Version: 1.1.0rc1\n"
    _wheel(dist, "1.1.0rc1")
    _sdist(dist, ("demo/PKG-INFO", text))
    monkeypatch.setattr(release_verify_dist, "MAX_METADATA_BYTES", len(text) - 1)
    results = verify_dist(repo, base=tmp_path).artifacts
    assert ["is too large" in item.message for item in results] == [True, True]
    monkeypatch.setattr(release_verify_dist, "MAX_METADATA_BYTES", len(text))
    assert [i.status for i in verify_dist(repo, base=tmp_path).artifacts] == ["unreadable", "ok"]
    monkeypatch.setattr(release_verify_dist, "MAX_SDIST_BYTES", 1024)
    [_, sdist] = verify_dist(repo, base=tmp_path).artifacts
    assert "the unpacked archive is too large" in sdist.message


# -- image config -------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "statuses"),
    [
        ('{"config": {"Labels": {"%s": "1.1.0rc1"}}}', ["ok"]),
        (
            '[{"Config": {"Labels": {"%s": "1.1.0rc1"}}}, {"Config": {"%s": 1}}]',
            ["ok", "unreadable"],
        ),
        ('[{"Config": {"Labels": null}}]', ["unreadable"]),
        ('[{"Config": {"Labels": {"%s": ""}}}]', ["unreadable"]),
        ('["x"]', ["unreadable"]),
        ("{}", ["unreadable"]),
        ("[]", ["unreadable"]),
        ("{", ["unreadable"]),
        (None, ["unreadable"]),
    ],
)
def test_image_config(
    tmp_path: Path, repo: RrtConfig, text: str | None, statuses: list[str]
) -> None:
    (tmp_path / "dist").rmdir()
    if text is not None:
        filled = text.replace("%s", IMAGE_VERSION_LABEL)
        (tmp_path / "image.json").write_text(filled, encoding="utf-8")
    result = verify_dist(repo, base=tmp_path, image_config="image.json")
    assert [item.status for item in result.artifacts] == statuses
    assert result.ok is (statuses == ["ok"])


# -- nothing to compare -------------------------------------------------------


def test_nothing_to_check_is_a_failure(tmp_path: Path, repo: RrtConfig) -> None:
    result = verify_dist(repo, base=tmp_path)
    assert (result.ok, result.error) == (False, "dist holds no wheel, sdist or .mcpb bundle")
    (tmp_path / "dist" / "demo-1.1.0.tgz").write_bytes(b"npm")
    (tmp_path / "dist" / "sub.whl").mkdir()
    result = verify_dist(repo, base=tmp_path)
    assert (result.ok, result.artifacts[0].status) == (False, "not-checked")
    assert len(result.artifacts) == 1
    _wheel(tmp_path / "dist", "1.1.0rc1")
    assert verify_dist(repo, base=tmp_path).ok


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"directory": "gone"}, "gone is not a directory"),
        ({"directory": "gone", "image_config": "image.json"}, "gone is not a directory"),
        ({"tag": "vnext"}, "'next' is no final"),
        ({"group": "nope"}, "Unknown version group"),
        ({"directory": "a\0b"}, "null"),
    ],
)
def test_wrong_input(tmp_path: Path, repo: RrtConfig, kwargs: dict[str, str], message: str) -> None:
    result = verify_dist(repo, base=tmp_path, **kwargs)  # ty: ignore[invalid-argument-type]
    assert not result.ok
    assert message in (result.error or "")


def test_no_default_dist_without_an_image(tmp_path: Path, repo: RrtConfig) -> None:
    (tmp_path / "dist").rmdir()
    assert verify_dist(repo, base=tmp_path).error == "dist is not a directory"


# -- confinement --------------------------------------------------------------


def test_a_confined_run_never_leaves_the_repository(tmp_path: Path, repo: RrtConfig) -> None:
    inside = tmp_path / "in"
    (inside / "dist").mkdir(parents=True)
    wheel = _wheel(tmp_path, "1.1.0rc1", "out.whl")
    _image(tmp_path / "image.json", "1.1.0rc1")
    (inside / "dist" / "link.whl").symlink_to(wheel)
    (inside / "dist" / "gone.whl").symlink_to(inside / "nothing")
    for path in ("..", str(tmp_path)):
        result = verify_dist(repo, base=inside, directory=path, confine=True)
        assert "outside the repository" in (result.error or "")
    result = verify_dist(repo, base=inside, image_config="../image.json", confine=True)
    assert "outside the repository" in (result.error or "")
    [gone, link] = verify_dist(repo, base=inside, confine=True).artifacts
    assert "no regular file" in gone.message
    assert "outside the repository" in link.message
    [_, link] = verify_dist(repo, base=inside).artifacts
    assert link.status == "ok"


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs named pipes")
def test_a_pipe_does_not_block(tmp_path: Path, repo: RrtConfig) -> None:
    os.mkfifo(tmp_path / "dist" / "pipe.whl")
    [item] = verify_dist(repo, base=tmp_path).artifacts
    assert "no regular file" in item.message


# -- command ------------------------------------------------------------------


def test_command(tmp_path: Path, repo: RrtConfig, capsys: pytest.CaptureFixture[str]) -> None:
    dist = tmp_path / "dist"
    assert _run([]) == 1
    assert "holds no wheel" in capsys.readouterr().err
    (dist / "notes.txt").write_text("x", encoding="utf-8")
    assert _run([]) == 1
    captured = capsys.readouterr()
    assert "notes.txt: not checked" in captured.out
    assert "holds no wheel" in captured.err
    _wheel(dist, "1.1.0rc1")
    assert _run(["dist", "--group=default", "--tag=v1.1.0-rc.1"]) == 0
    assert "Every checked file holds 1.1.0-rc.1." in capsys.readouterr().out
    assert _run(["--tag=v1.1.0"]) == 1
    captured = capsys.readouterr()
    assert "holds 1.1.0rc1, the release is 1.1.0" in captured.out
    assert "1 file does not match v1.1.0." in captured.err
    _image(tmp_path / "image.json", None)
    assert _run(["--tag=v1.1.0", "--image-config=image.json"]) == 1
    assert "2 files do not match v1.1.0." in capsys.readouterr().err


def test_json_is_one_object_on_every_path(
    tmp_path: Path, repo: RrtConfig, capsys: pytest.CaptureFixture[str]
) -> None:
    _wheel(tmp_path / "dist", "1.1.0rc1")
    assert _run(["--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert (result["ok"], result["version"], result["group"]) == (True, "1.1.0rc1", "default")
    assert set(result["artifacts"][0]) == {
        "path", "kind", "status", "message", "found", "expected",
    }  # fmt: skip
    for name in (".rrt.toml", "pyproject.toml"):
        (tmp_path / name).unlink()
    assert _run(["--json", "--tag=v1.0.0"]) == 1
    result = json.loads(capsys.readouterr().out)
    assert (result["ok"], result["tag"]) == (False, "v1.0.0")
    assert result["error"]


def test_the_bundle_of_this_repository_is_checked(tmp_path: Path) -> None:
    """CI builds the bundle from the wheel, whose version has the PEP 440 spelling."""
    config = load_or_autodetect_config(_ROOT)
    for version, ok in (("99.1.0rc1", True), ("99.1.0", False)):
        _bundle(tmp_path, version)
        result = verify_dist(config, base=tmp_path, directory=".", tag="v99.1.0-rc.1")
        assert result.ok is ok
        assert result.artifacts[0].expected == "99.1.0-rc.1"


def test_zero_padded_calendar_versions_agree(tmp_path: Path, repo: RrtConfig) -> None:
    """Python build tools drop the zeros, also in a bundle made from a wheel."""
    _bundle(tmp_path / "dist", "2026.5.15")
    image = _image(tmp_path / "image.json", "2026.5.15")
    result = verify_dist(repo, base=tmp_path, tag="v2026.05.15", image_config=str(image))
    assert {item.status for item in result.artifacts} == {"ok"}


def test_a_required_kind_must_be_there(
    repo: RrtConfig, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _wheel(tmp_path / "dist", "1.1.0rc1")
    assert verify_dist(repo, base=tmp_path, require=("wheel", "wheel")).ok
    result = verify_dist(repo, base=tmp_path, require=("wheel", "sdist", "mcpb"))
    assert (result.ok, result.error) == (False, "dist holds no sdist and no mcpb")
    args = cli.build_parser().parse_args(["release", "verify-dist", "--require", "sdist"])
    assert args.handler(args) == 1
    shown = capsys.readouterr()
    assert "dist holds no sdist" in shown.err
    assert "holds 1.1.0rc1" in shown.out
