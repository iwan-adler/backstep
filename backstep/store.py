"""Trace files are SQLite databases, which makes time-travel queries plain SQL.

"What were the local variables of frame F at step N?" is, for each name, the
latest change in F at or before N. "When did x last change?" is a single
indexed lookup. Nothing has to be replayed from the start.
"""
from __future__ import annotations

import os
import sqlite3

SCHEMA = """
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE files (file_id INTEGER PRIMARY KEY, path TEXT, source TEXT);
CREATE TABLE frames (frame_id INTEGER PRIMARY KEY, parent_id INTEGER, func TEXT, file_id INTEGER,
                     first_line INTEGER, call_step INTEGER, end_step INTEGER, retval TEXT, exc TEXT);
CREATE TABLE steps (step INTEGER PRIMARY KEY, frame_id INTEGER, line INTEGER, kind TEXT, depth INTEGER);
CREATE TABLE changes (step INTEGER, frame_id INTEGER, name TEXT, value TEXT);
CREATE TABLE output (step INTEGER, stream TEXT, text TEXT);
CREATE TABLE exceptions (step INTEGER, frame_id INTEGER, value TEXT);
"""
INDEXES = """
CREATE INDEX changes_by_var ON changes (frame_id, name, step);
CREATE INDEX changes_by_step ON changes (step);
CREATE INDEX steps_by_frame ON steps (frame_id, step);
CREATE INDEX steps_by_line ON steps (line, step);
CREATE INDEX output_by_step ON output (step);
"""


class Trace:
    def __init__(self, path: str):
        self.path = path
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.meta = dict(self.db.execute("SELECT key, value FROM meta"))
        self.n_steps = int(self.meta.get("steps", 0))

    @classmethod
    def write(cls, path: str, rec, sources: dict[str, str], meta: dict[str, str]) -> "Trace":
        if os.path.exists(path):
            os.remove(path)
        db = sqlite3.connect(path)
        db.executescript(SCHEMA)
        db.executemany("INSERT INTO meta VALUES (?, ?)", meta.items())
        db.executemany("INSERT INTO files VALUES (?, ?, ?)", [(fid, p, sources.get(p, "")) for p, fid in rec.files.items()])
        db.executemany("INSERT INTO frames VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", [(k, *v) for k, v in rec.frames.items()])
        db.executemany("INSERT INTO steps VALUES (?, ?, ?, ?, ?)", rec.steps)
        db.executemany("INSERT INTO changes VALUES (?, ?, ?, ?)", rec.changes)
        db.executemany("INSERT INTO output VALUES (?, ?, ?)", rec.output)
        db.executemany("INSERT INTO exceptions VALUES (?, ?, ?)", rec.exceptions)
        db.executescript(INDEXES)
        db.commit()
        db.close()
        return cls(path)

    def q(self, sql: str, *args):
        return self.db.execute(sql, args).fetchall()

    def q1(self, sql: str, *args):
        return self.db.execute(sql, args).fetchone()
