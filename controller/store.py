"""Short SQLite transactions. Calibration errors are diametral, tolerances radial."""

import json
import sqlite3
import time
from contextlib import contextmanager


class Store:
    def __init__(self, root):
        self.root = root
        root.mkdir(parents=True, exist_ok=True)
        with self.db() as db:
            db.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS projects(
                id TEXT PRIMARY KEY, owner TEXT, created REAL, payload TEXT);
            CREATE INDEX IF NOT EXISTS by_owner ON projects(owner,created);
            CREATE TABLE IF NOT EXISTS fits(
                owner TEXT, printer TEXT, project TEXT UNIQUE, error REAL,
                first_fit INTEGER, tolerance REAL, created REAL);
            CREATE TABLE IF NOT EXISTS runs(ip TEXT, created REAL);
            """)

    @contextmanager
    def db(self):
        conn = sqlite3.connect(self.root / "spare.db", timeout=10)
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def admit(self, ip, limit):
        now = time.time()
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("DELETE FROM runs WHERE created<?", (now - 86400,))
            total, recent = db.execute(
                "SELECT count(*), count(*) FILTER(WHERE ip=? AND created>?) FROM runs",
                (ip, now - 3600),
            ).fetchone()
            if total >= limit or recent >= 3:
                return False
            db.execute("INSERT INTO runs VALUES(?,?)", (ip, now))
            return True

    def save(self, owner, project):
        with self.db() as db:
            db.execute(
                "INSERT INTO projects VALUES(?,?,?,?)",
                (project["id"], owner, time.time(), json.dumps(project)),
            )

    def project(self, owner, uid):
        with self.db() as db:
            row = db.execute(
                "SELECT payload FROM projects WHERE owner=? AND id=?", (owner, uid)
            ).fetchone()
            return json.loads(row[0]) if row else None

    def has_revision(self, owner, uid):
        with self.db() as db:
            return (
                db.execute(
                    "SELECT 1 FROM projects WHERE owner=? AND json_extract(payload,'$.parent')=? LIMIT 1",
                    (owner, uid),
                ).fetchone()
                is not None
            )

    def projects(self, owner):
        with self.db() as db:
            return [
                json.loads(row[0])
                for row in db.execute(
                    "SELECT payload FROM projects WHERE owner=? ORDER BY created DESC LIMIT 50",
                    (owner,),
                )
            ]

    def profile(self, owner, printer=None):
        with self.db() as db:
            if not printer:
                row = db.execute(
                    "SELECT printer FROM fits WHERE owner=? ORDER BY created DESC LIMIT 1",
                    (owner,),
                ).fetchone()
                printer = row[0] if row else "default"
            rows = db.execute(
                "SELECT error,first_fit,tolerance,project FROM fits WHERE owner=? AND printer=? ORDER BY created",
                (owner, printer),
            ).fetchall()
        return {
            "printer": printer,
            "tolerance_mm": rows[-1][2] if rows else 0.25,
            "first_pass_rate": sum(r[1] for r in rows) / len(rows) if rows else None,
            "history": [
                {
                    "error_mm": e,
                    "first_pass": bool(f),
                    "tolerance_mm": t,
                    "project_id": p,
                }
                for e, f, t, p in rows
            ],
            "absolute_error_reduction_mm": round(abs(rows[0][0]) - abs(rows[-1][0]), 4)
            if len(rows) > 1
            else None,
        }

    def feedback(self, owner, project, error, fit):
        printer = project["printer"]
        correction = 0 if fit else error / 2
        tol = round(
            min(1, max(0, project["parameters"]["tolerance_mm"] + correction)), 4
        )
        with self.db() as db:
            db.execute(
                "INSERT INTO fits VALUES(?,?,?,?,?,?,?)",
                (owner, printer, project["id"], error, int(fit), tol, time.time()),
            )
        return self.profile(owner, printer)
