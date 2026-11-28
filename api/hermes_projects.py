"""Read-only bridge from Hermes' per-profile ``projects.db`` to WebUI projects.

Hermes declares projects as folders (``project_folders``). A session belongs to the
project whose folder equals or is an ancestor of the session workspace; the deepest
folder wins. This module never writes to ``projects.db``.

Virtual project ids are prefixed ``hp:`` so they cannot collide with WebUI's own
12-hex project ids. An explicit WebUI ``project_id`` on a session always wins.
"""
from __future__ import annotations

import hashlib
import logging
import os
import sqlite3
import threading
from pathlib import Path

logger = logging.getLogger(__name__)

ID_PREFIX = "hp:"
_PALETTE = (
    "#4F8EF7", "#E8A33D", "#4CB782", "#C46BD6", "#E5645B",
    "#3BB5C9", "#9A8CF2", "#D9822B", "#6BB04B", "#E07BA0",
)
_CACHE_LOCK = threading.Lock()
_CACHE: dict[str, tuple[tuple, list[dict]]] = {}


def enabled() -> bool:
    return os.environ.get("HERMES_WEBUI_HERMES_PROJECTS", "1").strip().lower() not in {
        "0", "false", "no", "off",
    }


def is_virtual(project_id) -> bool:
    return isinstance(project_id, str) and project_id.startswith(ID_PREFIX)


def _norm(path: str) -> str:
    text = os.path.expanduser(str(path or "").strip())
    if not text:
        return ""
    return os.path.normpath(text)


def _color_for(hermes_id: str) -> str:
    digest = hashlib.sha1(hermes_id.encode("utf-8")).digest()
    return _PALETTE[digest[0] % len(_PALETTE)]


def _db_path(hermes_home) -> Path:
    return Path(hermes_home).expanduser() / "projects.db"


def _read(db: Path) -> list[dict]:
    uri = f"file:{db}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=2)
    try:
        conn.row_factory = sqlite3.Row
        projects = conn.execute(
            "SELECT id, slug, name, description, icon, color, primary_path "
            "FROM projects WHERE archived = 0"
        ).fetchall()
        folders = conn.execute(
            "SELECT pf.project_id AS pid, pf.path AS path FROM project_folders pf "
            "JOIN projects p ON p.id = pf.project_id WHERE p.archived = 0"
        ).fetchall()
    finally:
        conn.close()
    by_project: dict[str, list[str]] = {}
    for row in folders:
        folder = _norm(row["path"])
        if folder:
            by_project.setdefault(row["pid"], []).append(folder)
    out = []
    for row in projects:
        paths = by_project.get(row["id"], [])
        if not paths and row["primary_path"]:
            paths = [_norm(row["primary_path"])]
        if not paths:
            continue
        out.append({
            "hermes_id": row["id"],
            "slug": row["slug"],
            "name": row["name"],
            "color": row["color"] or _color_for(row["id"]),
            "icon": row["icon"],
            "description": row["description"],
            "folders": paths,
        })
    return out


DEFAULT_NAME = "~"
AUTO_MIN_SESSIONS = 2
AUTO_MAX = 40


def _home_dir() -> str:
    return _norm(os.path.expanduser("~"))


def _read_auto(state_db: Path, declared: list[dict]) -> list[dict]:
    """Auto projects: git roots (else cwd) in state.db not owned by a declared project."""
    uri = f"file:{state_db}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=2)
    try:
        rows = conn.execute(
            "SELECT COALESCE(NULLIF(git_repo_root, ''), cwd) AS root, COUNT(*) FROM sessions "
            "WHERE COALESCE(NULLIF(git_repo_root, ''), cwd) IS NOT NULL AND archived = 0 "
            "GROUP BY root HAVING COUNT(*) >= ? ORDER BY COUNT(*) DESC LIMIT ?",
            (AUTO_MIN_SESSIONS, AUTO_MAX * 3),
        ).fetchall()
    finally:
        conn.close()
    home = _home_dir()
    out = []
    for root, _count in rows:
        root = _norm(root)
        if not root or root == home or not os.path.isdir(root):
            continue
        if project_id_for(declared, root):
            continue
        hid = "auto:" + hashlib.sha1(root.encode("utf-8")).hexdigest()[:10]
        out.append({
            "hermes_id": hid,
            "slug": hid,
            "name": os.path.basename(root) or root,
            "color": _color_for(hid),
            "icon": None,
            "description": "auto",
            "folders": [root],
            "auto": True,
        })
        if len(out) >= AUTO_MAX:
            break
    return out


def _with_default(rows: list[dict]) -> list[dict]:
    """Guarantee a default project: the one whose folder is the home dir, else a virtual ``~``."""
    home = _home_dir()
    if any(home in p["folders"] for p in rows):
        return rows
    return rows + [{
        "hermes_id": "home",
        "slug": "home",
        "name": DEFAULT_NAME,
        "color": _color_for("home"),
        "icon": None,
        "description": "default",
        "folders": [home],
    }]


def default_project_id(projects: list[dict]) -> str | None:
    home = _home_dir()
    for p in projects:
        if home in p["folders"]:
            return ID_PREFIX + p["hermes_id"]
    return None


def load(hermes_home) -> list[dict]:
    """Declared + auto Hermes projects; ``[]`` when disabled, missing or unreadable."""
    if not enabled():
        return []
    db = _db_path(hermes_home)
    try:
        mtime = db.stat().st_mtime
    except OSError:
        return []
    state_db = Path(hermes_home).expanduser() / "state.db"
    try:
        state_mtime = state_db.stat().st_mtime
    except OSError:
        state_mtime = 0.0
    key = str(db)
    stamp = (mtime, int(state_mtime // 60))
    with _CACHE_LOCK:
        hit = _CACHE.get(key)
        if hit and hit[0] == stamp:
            return hit[1]
    try:
        rows = _read(db)
    except Exception:
        logger.debug("hermes projects.db unreadable at %s", db, exc_info=True)
        return []
    if state_mtime:
        try:
            rows = rows + _read_auto(state_db, rows)
        except Exception:
            logger.debug("hermes auto projects unavailable at %s", state_db, exc_info=True)
    rows = _with_default(rows)
    with _CACHE_LOCK:
        _CACHE[key] = (stamp, rows)
    return rows


def as_webui_projects(hermes_home, profile) -> list[dict]:
    """Virtual project dicts in the shape of ``projects.json`` rows."""
    return [
        {
            "project_id": ID_PREFIX + p["hermes_id"],
            "name": p["name"],
            "color": p["color"],
            "created_at": 0,
            "profile": profile,
            "source": "hermes",
            "readonly": True,
            "auto": bool(p.get("auto")),
            "folders": list(p["folders"]),
        }
        for p in load(hermes_home)
    ]


def _owns(folder: str, target: str) -> bool:
    if target == folder:
        return True
    stem = folder.rstrip(os.sep)
    return bool(stem) and target.startswith(stem + os.sep)


def project_id_for(projects: list[dict], workspace) -> str | None:
    """Virtual project id owning ``workspace`` (deepest folder wins), else ``None``."""
    target = _norm(workspace)
    if not target:
        return None
    best_id, best_len = None, -1
    for p in projects:
        for folder in p["folders"]:
            if _owns(folder, target) and len(folder) > best_len:
                best_id, best_len = ID_PREFIX + p["hermes_id"], len(folder)
    return best_id


def assign(rows: list[dict], hermes_home) -> int:
    """Fill ``project_id`` on rows that have none: owning folder, else the default ``~``."""
    projects = load(hermes_home)
    if not projects:
        return 0
    fallback = default_project_id(projects)
    changed = 0
    for row in rows:
        if not isinstance(row, dict) or row.get("project_id"):
            continue
        pid = project_id_for(projects, row.get("workspace")) or fallback
        if pid:
            row["project_id"] = pid
            row["project_source"] = "hermes"
            changed += 1
    return changed
