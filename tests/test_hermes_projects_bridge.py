import os
import sqlite3
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from api import hermes_projects as hp

AGENT = Path(os.path.expanduser("~/.hermes/hermes-agent"))
needs_agent = pytest.mark.skipif(
    not (AGENT / "tui_gateway" / "project_tree.py").exists(),
    reason="Hermes agent checkout with tui_gateway/project_tree.py not available",
)


def _make_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    work = tmp_path / "work"
    for d in (home, work / "outer" / "inner", work / "plain", work / "loose"):
        d.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(home / "projects.db")
    db.executescript(
        """
        CREATE TABLE projects (id TEXT PRIMARY KEY, slug TEXT, name TEXT, description TEXT,
            icon TEXT, color TEXT, board_slug TEXT, primary_path TEXT,
            created_at INTEGER, archived INTEGER DEFAULT 0);
        CREATE TABLE project_folders (project_id TEXT, path TEXT, label TEXT,
            is_primary INTEGER DEFAULT 0, added_at INTEGER, PRIMARY KEY (project_id, path));
        """
    )
    db.execute("INSERT INTO projects VALUES ('p_a','a','Outer',NULL,NULL,'#222222',NULL,NULL,0,0)")
    db.execute("INSERT INTO projects VALUES ('p_b','b','Inner',NULL,NULL,'#111111',NULL,NULL,0,0)")
    db.execute("INSERT INTO projects VALUES ('p_c','c','Gone',NULL,NULL,NULL,NULL,NULL,0,1)")
    db.execute("INSERT INTO projects VALUES ('p_e','e','Empty',NULL,NULL,NULL,NULL,NULL,0,0)")
    for pid, path in (
        ("p_a", work / "outer"), ("p_b", work / "outer" / "inner"),
        ("p_c", work / "gone"), ("p_e", work / "empty"),
    ):
        db.execute("INSERT INTO project_folders VALUES (?,?,NULL,0,0)", (pid, str(path)))
    db.commit()
    db.close()
    st = sqlite3.connect(home / "state.db")
    st.execute(
        "CREATE TABLE sessions (id TEXT PRIMARY KEY, title TEXT, source TEXT, started_at REAL,"
        " message_count INTEGER, cwd TEXT, git_repo_root TEXT, git_branch TEXT, archived INTEGER,"
        " parent_session_id TEXT, last_activity_at REAL)"
    )
    rows = [
        ("s_outer", str(work / "outer" / "x")),
        ("s_inner", str(work / "outer" / "inner" / "y")),
        ("s_plain", str(work / "plain")),
        ("s_plain2", str(work / "plain")),
        ("s_nocwd", None),
    ]
    for i, (sid, cwd) in enumerate(rows):
        st.execute(
            "INSERT INTO sessions VALUES (?,?,?,?,?,?,NULL,NULL,0,NULL,?)",
            (sid, sid, "local", 1000 + i, 3, cwd, 2000 + i),
        )
    st.commit()
    st.close()
    monkeypatch.setenv("HERMES_WEBUI_AGENT_DIR", str(AGENT))
    hp._CACHE.clear()
    return home


@needs_agent
def test_membership_matches_hermes_desktop_rules(tmp_path, monkeypatch):
    home = _make_home(tmp_path, monkeypatch)
    rows = [{"session_id": s} for s in ("s_outer", "s_inner", "s_plain", "s_nocwd")]
    hp.assign(rows, home)
    names = {p["project_id"]: p["name"] for p in hp.as_webui_projects(home, "default")}
    assert names[rows[0]["project_id"]] == "Outer"
    assert names[rows[1]["project_id"]] == "Inner"
    assert names[rows[2]["project_id"]] == "plain"
    assert all(r["project_id"].startswith("hp:") for r in rows)


@needs_agent
def test_declared_projects_always_listed_even_when_empty(tmp_path, monkeypatch):
    home = _make_home(tmp_path, monkeypatch)
    names = [p["name"] for p in hp.as_webui_projects(home, "default")]
    assert "Empty" in names and "Outer" in names
    assert "Gone" not in names


@needs_agent
def test_declared_before_auto_and_ranked(tmp_path, monkeypatch):
    home = _make_home(tmp_path, monkeypatch)
    projects = hp.as_webui_projects(home, "default")
    flags = [p["auto"] for p in projects]
    assert flags == sorted(flags)
    assert [p["order"] for p in projects] == list(range(len(projects)))
    assert all(p["readonly"] and p["source"] == "hermes" for p in projects)


@needs_agent
def test_explicit_project_id_is_kept(tmp_path, monkeypatch):
    home = _make_home(tmp_path, monkeypatch)
    row = {"session_id": "s_outer", "project_id": "abc123def456"}
    hp.assign([row], home)
    assert row["project_id"] == "abc123def456"


@needs_agent
def test_unknown_session_still_gets_a_project(tmp_path, monkeypatch):
    home = _make_home(tmp_path, monkeypatch)
    row = {"session_id": "not-in-state-db"}
    hp.assign([row], home)
    assert row["project_id"].startswith("hp:")


def test_disabled_and_missing_db(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_WEBUI_HERMES_PROJECTS", "0")
    assert hp.build(tmp_path) == {"projects": [], "owner": {}}
    monkeypatch.delenv("HERMES_WEBUI_HERMES_PROJECTS")
    assert hp.build(tmp_path / "nowhere") == {"projects": [], "owner": {}}


@needs_agent
def test_hermes_databases_are_never_written(tmp_path, monkeypatch):
    home = _make_home(tmp_path, monkeypatch)
    before = {n: (home / n).read_bytes() for n in ("projects.db", "state.db")}
    time.sleep(0.01)
    hp.as_webui_projects(home, "default")
    hp.assign([{"session_id": "s_outer"}], home)
    assert {n: (home / n).read_bytes() for n in before} == before


@needs_agent
def test_workspace_trust_follows_declared_projects(tmp_path, monkeypatch):
    home = _make_home(tmp_path, monkeypatch)
    work = tmp_path / "work"
    monkeypatch.setattr(
        "api.profiles.get_active_hermes_home", lambda: home, raising=False
    )
    assert hp.path_is_in_declared_project(work / "outer" / "inner")
    assert hp.path_is_in_declared_project(work / "outer" / "inner" / "deeper_does_not_matter")
    assert not hp.path_is_in_declared_project(work)
    assert not hp.path_is_in_declared_project(tmp_path)
    assert not hp.path_is_in_declared_project("/")
    assert not hp.path_is_in_declared_project(os.path.expanduser("~"))


@needs_agent
def test_umbrella_auto_roots_never_widen_trust(tmp_path, monkeypatch):
    home = _make_home(tmp_path, monkeypatch)
    work = tmp_path / "work"
    folders = hp._project_folders(home)
    assert str(work.resolve()) not in folders
    assert str(tmp_path.resolve()) not in folders


def test_disabled_never_trusts(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_WEBUI_HERMES_PROJECTS", "0")
    assert hp.path_is_in_declared_project(tmp_path) is False
