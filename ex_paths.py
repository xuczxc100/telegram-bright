"""Safe path helpers for ex-workspace (slug / version / exes root)."""

from __future__ import annotations

import os
import re
import tempfile
from pathlib import Path

SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,47}$")
VERSION_RE = re.compile(r"^[a-zA-Z0-9._-]{1,64}$")


class PathSafetyError(ValueError):
    pass


def exes_root() -> Path:
    raw = os.environ.get(
        "EX_EXES_ROOT",
        "/mnt/data/Data/private/ex-workspace/exes",
    )
    return Path(raw).resolve()


def skill_root() -> Path:
    raw = os.environ.get(
        "EX_SKILL_ROOT",
        "/mnt/data/Data/private/ex-workspace/.cursor/skills/create-ex",
    )
    return Path(raw).resolve()


def skills_dir() -> Path:
    raw = os.environ.get(
        "EX_SKILLS_DIR",
        "/mnt/data/Data/private/ex-workspace/.cursor/skills",
    )
    return Path(raw).resolve()


def validate_slug(slug: str) -> str:
    s = (slug or "").strip().lower()
    if not SLUG_RE.fullmatch(s):
        raise PathSafetyError(f"invalid slug: {slug!r}")
    if ".." in s or "/" in s or "\\" in s:
        raise PathSafetyError(f"invalid slug: {slug!r}")
    return s


def validate_version(version: str) -> str:
    v = (version or "").strip()
    if not VERSION_RE.fullmatch(v):
        raise PathSafetyError(f"invalid version: {version!r}")
    if ".." in v or "/" in v or "\\" in v:
        raise PathSafetyError(f"invalid version: {version!r}")
    return v


def _ensure_inside(root: Path, candidate: Path) -> Path:
    root_r = root.resolve()
    cand_r = candidate.resolve()
    try:
        cand_r.relative_to(root_r)
    except ValueError as exc:
        raise PathSafetyError(f"path escapes root: {candidate}") from exc
    return cand_r


def exe_dir(slug: str, *, must_exist: bool = False) -> Path:
    s = validate_slug(slug)
    root = exes_root()
    path = _ensure_inside(root, root / s)
    if must_exist and not path.is_dir():
        raise PathSafetyError(f"exe not found: {s}")
    if path.exists() and path.is_symlink():
        _ensure_inside(root, path)
    return path


def exe_file(slug: str, name: str, *, must_exist: bool = False) -> Path:
    allowed = {"SKILL.md", "memories.md", "persona.md", "meta.json"}
    if name not in allowed:
        raise PathSafetyError(f"invalid file name: {name!r}")
    base = exe_dir(slug, must_exist=must_exist)
    return _ensure_inside(exes_root(), base / name)


def version_dir(slug: str, version: str, *, must_exist: bool = True) -> Path:
    v = validate_version(version)
    base = exe_dir(slug, must_exist=True) / "versions"
    path = _ensure_inside(exes_root(), base / v)
    if must_exist and not path.exists():
        raise PathSafetyError(f"version not found: {slug}/{v}")
    return path


def list_versions(slug: str) -> list[str]:
    base = exe_dir(slug, must_exist=True) / "versions"
    if not base.is_dir():
        return []
    out = []
    for p in sorted(base.iterdir()):
        if p.name.startswith("."):
            continue
        try:
            validate_version(p.name)
            _ensure_inside(exes_root(), p)
        except PathSafetyError:
            continue
        out.append(p.name)
    return out


def atomic_write(path: Path, text: str, *, mode: int = 0o600) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=path.name, dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
        os.chmod(path, mode)
    finally:
        if os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass


def job_tmp_dir(job_id: str) -> Path:
    safe = re.sub(r"[^a-zA-Z0-9_-]", "_", job_id or "job")[:64]
    root = Path(os.environ.get("TMPDIR", "/var/lib/cursor-ex/tmp")).resolve()
    d = root / safe
    d.mkdir(parents=True, exist_ok=True)
    os.chmod(d, 0o700)
    return d
