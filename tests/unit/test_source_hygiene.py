"""No invisible character in source: a BOM or a NUL typed into a test or a
module is lost to a formatter or an editor and hides what the line means.
Write them as the escapes "\\ufeff" and "\\x00"."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
TEXT_SUFFIXES = {".py", ".md", ".toml", ".yaml", ".yml", ".cfg", ".txt"}
BOM = "\ufeff".encode()
NUL = b"\x00"


def _walked_files() -> list[Path]:
    found: list[Path] = []
    for folder in ("src", "tests", "tools", "docs", ".github"):  # a dot folder, as git lists it
        base = REPO / folder
        found.extend(
            p
            for p in sorted(base.rglob("*"))
            if p.is_file() and p.suffix in TEXT_SUFFIXES and "__pycache__" not in p.parts
        )
    found.extend(p for p in sorted(REPO.glob("*")) if p.is_file() and p.suffix in TEXT_SUFFIXES)
    return found


def _source_files() -> list[Path]:
    """The tracked text files (``git ls-files``), as docs/testing.md says. A
    tree with no ``.git`` (an sdist) is walked instead; a failing ``git`` is an
    error, never an empty scan."""
    if not (REPO / ".git").exists():
        return _walked_files()
    out = subprocess.run(
        ["git", "ls-files", "-z", "--cached"],
        cwd=REPO,
        capture_output=True,
        check=True,
    ).stdout.decode("utf-8")
    names = sorted(name for name in out.split(chr(0)) if name)
    return [
        REPO / name
        for name in names
        if Path(name).suffix in TEXT_SUFFIXES and (REPO / name).is_file()
    ]


def _offenders(files: list[Path], root: Path) -> list[str]:
    bad: list[str] = []
    for path in files:
        data = path.read_bytes()
        for name, needle in (("U+FEFF", BOM), ("NUL", NUL)):
            if needle in data:
                line = data[: data.index(needle)].count(b"\n") + 1
                bad.append(f"{path.relative_to(root)}:{line} holds a literal {name}")
    return bad


def test_no_source_file_holds_a_literal_bom_or_nul():
    files = _source_files()
    assert len(files) > 50  # the scan really found the tree
    assert _offenders(files, REPO) == []


def test_the_scan_reads_the_tracked_files():
    names = {p.relative_to(REPO).as_posix() for p in _source_files()}
    assert "tests/unit/test_source_hygiene.py" in names
    assert "pyproject.toml" in names
    if (REPO / ".git").exists() or (REPO / ".github").exists():
        # tracked, outside src, tests, tools and docs; an sdist may not carry it
        assert ".github/workflows/ci.yml" in names
    assert not any("__pycache__" in name or name.startswith(".venv") for name in names)


def test_a_tree_with_no_git_folder_is_walked_dot_folders_included(tmp_path, monkeypatch):
    """An sdist has no ``.git``: the walk lists the same text files, ``.github``
    among them, and never fails for the missing folder."""
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.py").write_text("x = 1\n", encoding="ascii")
    (tmp_path / ".github" / "workflows").mkdir(parents=True)
    (tmp_path / ".github" / "workflows" / "ci.yml").write_text("on: push\n", encoding="ascii")
    (tmp_path / "pyproject.toml").write_text("[project]\n", encoding="ascii")
    monkeypatch.setattr(sys.modules[__name__], "REPO", tmp_path)
    names = {p.relative_to(tmp_path).as_posix() for p in _source_files()}
    assert names == {"src/a.py", ".github/workflows/ci.yml", "pyproject.toml"}


def test_the_scan_catches_a_literal_bom_and_a_nul(tmp_path):
    (tmp_path / "a.py").write_bytes(b"x = " + BOM + b"\n")
    (tmp_path / "b.py").write_bytes(b"x\n\ny = " + NUL + b"\n")
    (tmp_path / "c.py").write_text('x = "\\ufeff"\n', encoding="ascii")  # the escape is fine
    (tmp_path / "d.py").write_text('x = "\\x00"\n', encoding="ascii")  # so is this one
    files = sorted(tmp_path.glob("*.py"))
    assert _offenders(files, tmp_path) == [
        "a.py:1 holds a literal U+FEFF",
        "b.py:3 holds a literal NUL",
    ]
