import os
import sqlite3
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from api import hermes_projects as hp


def _make_home(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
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
    db.execute("INSERT INTO projects VALUES ('p_a','a','Outer',NULL,NULL,NULL,NULL,NULL,0,0)")
    db.execute("INSERT INTO projects VALUES ('p_b','b','Inner',NULL,NULL,'#111111',NULL,NULL,0,0)")
    db.execute("INSERT INTO projects VALUES ('p_c','c','Gone',NULL,NULL,NULL,NULL,NULL,0,1)")
    for pid, path in (("p_a", "/w/outer"), ("p_b", "/w/outer/inner"), ("p_c", "/w/gone")):
        db.execute("INSERT INTO project_folders VALUES (?,?,NULL,0,0)", (pid, path))
    db.commit()
    db.close()
    return home


def test_deepest_folder_wins_and_archived_ignored(tmp_path):
    home = _make_home(tmp_path)
    rows = [
        {"workspace": "/w/outer/x"},
        {"workspace": "/w/outer/inner/y"},
        {"workspace": "/w/outerish"},
        {"workspace": "/w/gone/z"},
    ]
    hp.assign(rows, home)
    assert rows[0]["project_id"] == "hp:p_a"
    assert rows[1]["project_id"] == "hp:p_b"
    home_pid = hp.default_project_id(hp.load(home))
    assert home_pid and home_pid.startswith("hp:")
    assert rows[2]["project_id"] == home_pid
    assert rows[3]["project_id"] == home_pid


def test_explicit_project_id_is_kept(tmp_path):
    home = _make_home(tmp_path)
    row = {"workspace": "/w/outer/x", "project_id": "abc123def456"}
    hp.assign([row], home)
    assert row["project_id"] == "abc123def456"


def test_projects_are_read_only_virtual(tmp_path):
    home = _make_home(tmp_path)
    projects = hp.as_webui_projects(home, "default")
    assert {p["name"] for p in projects} == {"Outer", "Inner", "~"}
    assert all(p["project_id"].startswith("hp:") and p["readonly"] for p in projects)
    assert next(p for p in projects if p["name"] == "Inner")["color"] == "#111111"


def test_disabled_and_missing_db(tmp_path, monkeypatch):
    home = _make_home(tmp_path)
    monkeypatch.setenv("HERMES_WEBUI_HERMES_PROJECTS", "0")
    assert hp.load(home) == []
    monkeypatch.delenv("HERMES_WEBUI_HERMES_PROJECTS")
    assert hp.load(tmp_path / "nowhere") == []


def test_projects_db_is_never_written(tmp_path):
    home = _make_home(tmp_path)
    before = (home / "projects.db").read_bytes()
    time.sleep(0.01)
    hp.load(home)
    hp.assign([{"workspace": "/w/outer/x"}], home)
    assert (home / "projects.db").read_bytes() == before


def test_every_row_gets_a_project_with_home_default(tmp_path):
    home = _make_home(tmp_path)
    rows = [{"workspace": ""}, {"workspace": None}, {"workspace": "/elsewhere/x"}, {}]
    hp.assign(rows, home)
    ids = {r["project_id"] for r in rows}
    assert len(ids) == 1
    default = next(p for p in hp.as_webui_projects(home, "default") if p["project_id"] in ids)
    assert default["name"] == "~"
