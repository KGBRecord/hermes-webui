"""Hermes Desktop's project grouping, reused as-is by the WebUI sidebar.

Desktop groups sessions with ``tui_gateway/project_tree.build_tree``. Rather than
re-implement its rules, this module loads that very file from the Hermes agent
checkout (it is pure Python; git access is injected), feeds it the same inputs
(``projects.db`` + ``state.db`` sessions) and exposes the result as WebUI projects.

* Declared projects come from ``projects.db`` (read-only; never written).
* Auto projects (git roots / non-git folders with sessions) and the Home bucket
  come from ``build_tree`` itself, so membership and ordering match Desktop.
* Virtual ids carry the ``hp:`` prefix so they never collide with WebUI's own ids.
  An explicit WebUI ``project_id`` on a session always wins.
"""
from __future__ import annotations

import hashlib
import importlib.util
import logging
import os
import sqlite3
import subprocess
import threading
from pathlib import Path

logger = logging.getLogger(__name__)

ID_PREFIX = "hp:"
HOME_ID = "__no_project__"
HOME_LABEL = "Home"
_EXCLUDED_SOURCES = (
    "cron", "kanban", "oneshot", "telegram", "discord", "slack", "whatsapp",
    "signal", "matrix", "email", "sms", "webhook", "api_server",
)
_PALETTE = (
    "#4F8EF7", "#E8A33D", "#4CB782", "#C46BD6", "#E5645B",
    "#3BB5C9", "#9A8CF2", "#D9822B", "#6BB04B", "#E07BA0",
)
_LOCK = threading.Lock()
_MODULE: dict = {}
_CACHE: dict[str, tuple[tuple, dict]] = {}
_GIT_TIMEOUT = 1.5
_git_cache: dict[str, str] = {}


def enabled() -> bool:
    return os.environ.get("HERMES_WEBUI_HERMES_PROJECTS", "1").strip().lower() not in {
        "0", "false", "no", "off",
    }


def is_virtual(project_id) -> bool:
    return isinstance(project_id, str) and project_id.startswith(ID_PREFIX)


def _color_for(key: str) -> str:
    return _PALETTE[hashlib.sha1(key.encode("utf-8")).digest()[0] % len(_PALETTE)]


def _agent_dir(hermes_home) -> Path:
    override = os.environ.get("HERMES_WEBUI_AGENT_DIR")
    return Path(override).expanduser() if override else Path(hermes_home).expanduser() / "hermes-agent"


def _tree_module(hermes_home):
    """Load Hermes' own ``project_tree.py`` without importing the agent package."""
    path = _agent_dir(hermes_home) / "tui_gateway" / "project_tree.py"
    key = str(path)
    with _LOCK:
        if key in _MODULE:
            return _MODULE[key]
        mod = None
        try:
            spec = importlib.util.spec_from_file_location("hermes_project_tree_vendored", path)
            if spec is None or spec.loader is None:
                raise ImportError(f"cannot load {path}")
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
        except Exception:
            logger.warning("Hermes project_tree unavailable at %s", path, exc_info=True)
            mod = None
        _MODULE[key] = mod
        return mod


def _git(cwd: str, *args: str) -> str:
    if not cwd or not os.path.isdir(cwd):
        return ""
    try:
        out = subprocess.run(
            ["git", "-C", cwd, *args], capture_output=True, text=True,
            timeout=_GIT_TIMEOUT, check=False,
        )
        return out.stdout.strip() if out.returncode == 0 else ""
    except Exception:
        return ""


def _resolve(cwd: str):
    """Same contract as ``tui_gateway.git_probe.resolve``: common repo root + checkout root."""
    hit = _git_cache.get(cwd)
    if hit is None:
        top = _git(cwd, "rev-parse", "--show-toplevel")
        common = ""
        if top:
            gitdir = _git(cwd, "rev-parse", "--path-format=absolute", "--git-common-dir")
            if gitdir:
                gitdir = os.path.realpath(gitdir)
                if os.path.basename(gitdir) == ".git":
                    common = os.path.dirname(gitdir).replace(os.sep, "/")
        hit = f"{top}\n{common or top}" if top else ""
        _git_cache[cwd] = hit
    if not hit:
        return None
    top, common = hit.split("\n", 1)
    return {"repo_root": common, "worktree_root": top}


def _non_workspace_dirs() -> set[str]:
    home = os.path.realpath(os.path.expanduser("~"))
    cands = (os.sep, home, os.path.dirname(home), "/home", "/Users")
    return {os.path.normcase(os.path.realpath(p)) for p in cands if p}


def _junk_root(hermes_home):
    hh = os.path.realpath(str(Path(hermes_home).expanduser()))
    bad = _non_workspace_dirs()

    def junk(root: str) -> bool:
        if not root:
            return True
        real = os.path.realpath(root)
        return os.path.normcase(real) in bad or real == hh or real.startswith(hh + os.sep)

    return junk


def _junk_cwd(hermes_home):
    hh = os.path.normcase(os.path.realpath(str(Path(hermes_home).expanduser())))
    bad = _non_workspace_dirs()

    def junk(cwd: str) -> bool:
        if not cwd:
            return True
        real = os.path.normcase(os.path.realpath(cwd))
        return real in bad or real == hh

    return junk


def _read_projects(db: Path) -> list[dict]:
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=2)
    try:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT id, slug, name, description, icon, color, primary_path, created_at "
            "FROM projects WHERE archived = 0"
        ).fetchall()
        folders = conn.execute(
            "SELECT project_id, path, label, is_primary, added_at FROM project_folders "
            "ORDER BY is_primary DESC, added_at ASC"
        ).fetchall()
    finally:
        conn.close()
    by_pid: dict[str, list[dict]] = {}
    for f in folders:
        by_pid.setdefault(f["project_id"], []).append({
            "path": f["path"], "label": f["label"],
            "is_primary": bool(f["is_primary"]), "added_at": f["added_at"],
        })
    out = []
    for r in rows:
        d = {k: r[k] for k in r.keys()}
        d["archived"] = False
        d["folders"] = by_pid.get(r["id"], [])
        out.append(d)
    return out


def _read_sessions(db: Path, limit: int = 5000) -> list[dict]:
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=3)
    try:
        conn.row_factory = sqlite3.Row
        cols = {r[1] for r in conn.execute("PRAGMA table_info(sessions)")}

        def pick(col: str, fallback: str = "NULL") -> str:
            return f"s.{col}" if col in cols else f"{fallback} AS {col}"

        activity = "s.last_activity_at" if "last_activity_at" in cols else "NULL"
        marks = ",".join("?" for _ in _EXCLUDED_SOURCES)
        q = (
            f"SELECT s.id, s.title, s.source, s.started_at, s.message_count, {pick('cwd')}, "
            f"{pick('git_repo_root')}, {pick('git_branch')}, {pick('archived', '0')}, "
            f"COALESCE({activity}, s.started_at) AS last_active "
            "FROM sessions s WHERE s.parent_session_id IS NULL AND COALESCE(s.message_count,0) >= 1 "
            f"AND COALESCE(s.archived,0) = 0 AND s.source NOT IN ({marks}) "
            "ORDER BY last_active DESC LIMIT ?"
        )
        rows = conn.execute(q, (*_EXCLUDED_SOURCES, limit)).fetchall()
    finally:
        conn.close()
    return [{
        "id": r["id"], "title": r["title"], "source": r["source"],
        "started_at": r["started_at"] or 0,
        "last_active": r["last_active"] or r["started_at"] or 0,
        "message_count": r["message_count"] or 0, "cwd": r["cwd"],
        "git_repo_root": r["git_repo_root"], "git_branch": r["git_branch"],
        "archived": bool(r["archived"]), "parent_session_id": None, "is_active": False,
    } for r in rows]


def build(hermes_home) -> dict:
    """Desktop-identical tree: ``{"projects": [node], "owner": {session_id: node_id}}``."""
    empty = {"projects": [], "owner": {}}
    if not enabled():
        return empty
    home = Path(hermes_home).expanduser()
    pdb, sdb = home / "projects.db", home / "state.db"
    if not pdb.exists() or not sdb.exists():
        return empty
    try:
        stamp = (pdb.stat().st_mtime_ns, int(sdb.stat().st_mtime // 60))
    except OSError:
        return empty
    key = str(home)
    with _LOCK:
        hit = _CACHE.get(key)
        if hit and hit[0] == stamp:
            return hit[1]
    mod = _tree_module(home)
    if mod is None:
        return empty
    try:
        tree = mod.build_tree(
            _read_projects(pdb), _read_sessions(sdb), [], _resolve,
            hydrate=False, preview_limit=0,
            is_junk_root=_junk_root(home), is_junk_cwd=_junk_cwd(home),
            exists=os.path.isdir,
        )
    except Exception:
        logger.warning("Hermes project tree failed", exc_info=True)
        return empty
    owner: dict[str, str] = {}
    nodes = []
    for node in tree["projects"]:
        nid = node["id"]
        nodes.append({
            "id": nid, "label": node["label"], "path": node.get("path"),
            "color": node.get("color"), "isAuto": bool(node.get("isAuto")),
            "isHome": bool(node.get("isNoProject")),
            "sessionCount": node.get("sessionCount", 0),
            "lastActive": node.get("lastActive", 0),
        })
        for sid in node.get("sessionIds") or []:
            owner[sid] = nid
    result = {"projects": nodes, "owner": owner}
    with _LOCK:
        _CACHE[key] = (stamp, result)
    return result


def _vid(node_id: str) -> str:
    return ID_PREFIX + node_id


def _label(node: dict) -> str:
    return HOME_LABEL if node["isHome"] else node["label"]


def as_webui_projects(hermes_home, profile) -> list[dict]:
    """Projects in Desktop order: Home first, declared before auto, then by recency."""
    tree = build(hermes_home)
    nodes = [n for n in tree["projects"] if n["isHome"] or n["sessionCount"] > 0 or not n["isAuto"]]

    def order(n):
        return (
            0 if n["isHome"] else 1,
            1 if n["isAuto"] else 0,
            0 if n["sessionCount"] > 0 else 1,
            -(n["lastActive"] or 0),
            _label(n).lower(),
        )

    out = []
    for rank, n in enumerate(sorted(nodes, key=order)):
        out.append({
            "project_id": _vid(n["id"]), "name": _label(n),
            "color": n["color"] or _color_for(n["id"]), "created_at": 0,
            "profile": profile, "source": "hermes", "readonly": True,
            "auto": n["isAuto"], "is_home": n["isHome"],
            "session_count": n["sessionCount"], "order": rank,
        })
    return out


def _default_node_id(tree: dict) -> str | None:
    """Where unplaced sessions go: the project rooted at the user's home (``~``), else Home."""
    home = os.path.normcase(os.path.realpath(os.path.expanduser("~")))
    for n in tree["projects"]:
        path = n.get("path")
        if path and os.path.normcase(os.path.realpath(path)) == home:
            return n["id"]
    return next((n["id"] for n in tree["projects"] if n["isHome"]), None)


def default_project_id(hermes_home) -> str | None:
    nid = _default_node_id(build(hermes_home))
    return _vid(nid) if nid else None


def assign(rows: list[dict], hermes_home) -> int:
    """Set ``project_id`` on rows without one, from the Desktop tree; unknown rows -> Home."""
    tree = build(hermes_home)
    if not tree["projects"] and not tree["owner"]:
        return 0
    owner = tree["owner"]
    fallback = _default_node_id(tree)
    changed = 0
    for row in rows:
        if not isinstance(row, dict) or row.get("project_id"):
            continue
        nid = None
        for sid in (row.get("session_id"), row.get("_lineage_root_id"), row.get("_lineage_tip_id")):
            if sid and sid in owner:
                nid = owner[sid]
                break
        if nid is None:
            nid = fallback
        if nid:
            row["project_id"] = _vid(nid)
            row["project_source"] = "hermes"
            changed += 1
    return changed


def _project_folders(hermes_home) -> list[str]:
    """Real paths of Hermes project folders: declared ones plus safe auto roots (read-only).

    Auto-project roots are added only when they are not umbrella directories (see
    ``_safe_auto_roots``).
    """
    folders: list[str] = []
    pdb = Path(hermes_home).expanduser() / "projects.db"
    if pdb.exists():
        try:
            conn = sqlite3.connect(f"file:{pdb}?mode=ro", uri=True, timeout=2)
            try:
                rows = conn.execute(
                    "SELECT pf.path FROM project_folders pf JOIN projects p ON p.id = pf.project_id "
                    "WHERE p.archived = 0"
                ).fetchall()
            finally:
                conn.close()
            folders += [r[0] for r in rows if r[0]]
        except Exception:
            pass
    declared = [os.path.realpath(f) for f in dict.fromkeys(folders)]
    return declared + _safe_auto_roots(hermes_home, declared)


def _is_ancestor(parent: str, child: str) -> bool:
    return child != parent and child.startswith(parent.rstrip(os.sep) + os.sep)


def _safe_auto_roots(hermes_home, declared: list[str]) -> list[str]:
    """Auto-project roots Hermes derived from sessions the user really ran, minus catch-alls.

    A root that contains a declared folder or another auto root (``/Volumes/CV3/Projects``)
    is an umbrella directory, not a project, and would widen the sandbox: it is dropped.
    """
    try:
        roots = [os.path.realpath(n["path"]) for n in build(hermes_home)["projects"]
                 if n.get("isAuto") and n.get("path") and n.get("sessionCount", 0) > 0]
    except Exception:
        return []
    roots = list(dict.fromkeys(roots))
    everything = roots + declared
    return [r for r in roots if not any(_is_ancestor(r, other) for other in everything)]


def path_is_in_declared_project(candidate, profile=None) -> bool:
    """True when ``candidate`` is a Hermes project folder (declared, or a safe auto root) or inside one.

    Never trusts ``/`` or the user's home as a project folder (a catch-all project must
    not widen the sandbox); the caller already rejected system roots.
    """
    if not enabled():
        return False
    try:
        from api import profiles as profiles_api
        home = profiles_api.get_hermes_home_for_profile(profile) if profile else profiles_api.get_active_hermes_home()
    except Exception:
        return False
    target = os.path.realpath(str(candidate))
    too_broad = {os.sep, os.path.realpath(os.path.expanduser("~"))}
    for folder in _project_folders(home):
        if folder in too_broad:
            continue
        if target == folder or target.startswith(folder.rstrip(os.sep) + os.sep):
            return True
    return False
