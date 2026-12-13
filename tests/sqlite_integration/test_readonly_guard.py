# -*- coding: utf-8 -*-
"""Rework: output-path protection by file identity, not by string path.

Why a separate test: string comparison misses three cases - a
dot-dot detour, a hard link, and SQLite sidecar files. None of them show
up on a normal run; they only surface when an input file has already been
overwritten, so they are asserted directly here.
"""
from __future__ import annotations

import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "scripts"))

from readonly_guard import find_conflict, guard_output, same_file  # noqa: E402


def test_same_path_is_detected(tmp_path):
    f = tmp_path / "a.json"
    f.write_text("{}", encoding="utf-8")
    assert same_file(str(f), str(f)) is True


def test_guard_refuses_when_file_identity_cannot_be_verified(tmp_path, monkeypatch):
    def denied(*paths):
        raise PermissionError("identity unavailable")

    monkeypatch.setattr(os.path, "samefile", denied)
    error = guard_output(str(tmp_path / "out.json"), [("db", str(tmp_path / "core.db"))])
    assert "cannot verify" in error


def test_relative_dotdot_route_is_detected(tmp_path):
    f = tmp_path / "a.json"
    f.write_text("{}", encoding="utf-8")
    shadow = str(tmp_path / "sub" / ".." / "a.json")
    assert same_file(shadow, str(f)) is True


def test_hard_link_is_detected(tmp_path):
    f = tmp_path / "a.json"
    f.write_text("{}", encoding="utf-8")
    link = tmp_path / "link.json"
    try:
        os.link(f, link)
    except OSError:
        pytest.skip("hard links unavailable on this filesystem")
    assert same_file(str(link), str(f)) is True


def test_different_files_are_not_confused(tmp_path):
    a = tmp_path / "a.json"
    b = tmp_path / "b.json"
    a.write_text("{}", encoding="utf-8")
    b.write_text("{}", encoding="utf-8")
    assert same_file(str(a), str(b)) is False


def test_sqlite_sidecar_is_protected(tmp_path):
    db = tmp_path / "core.db"
    db.write_text("x", encoding="utf-8")
    wal = str(db) + "-wal"
    open(wal, "w").close()
    label, hit = find_conflict(wal, [("core database", str(db))])
    assert label == "core database"
    assert hit.endswith("-wal")


def test_catalog_file_is_protected(tmp_path):
    cat = tmp_path / "catalog.json"
    cat.write_text("{}", encoding="utf-8")
    label, hit = find_conflict(str(cat), [("asset catalog", str(cat))])
    assert label == "asset catalog"


def test_clean_output_path_passes(tmp_path):
    db = tmp_path / "core.db"
    db.write_text("x", encoding="utf-8")
    out = tmp_path / "proposal.json"
    assert guard_output(str(out), [("core database", str(db))]) == ""


def test_guard_message_names_the_input(tmp_path):
    db = tmp_path / "core.db"
    db.write_text("x", encoding="utf-8")
    msg = guard_output(str(db), [("core database", str(db))])
    assert "core database" in msg
    assert "read-only" in msg
