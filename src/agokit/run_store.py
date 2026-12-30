"""Durable replay journal for trusted, local workflow callers."""

import hashlib
import json
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path

from .execution import OnHold

FINAL = {"completed", "failed", "cancelled"}


def encode(value):
    return json.dumps(
        value, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":")
    )


def digest(value):
    return hashlib.sha256(encode(value).encode()).hexdigest()


class RunStore:
    def __init__(self, directory):
        self.folder = Path(directory)
        self.folder.mkdir(parents=True, exist_ok=True)
        with self.transaction() as db:
            db.executescript("""
            CREATE TABLE IF NOT EXISTS runs(
              id TEXT PRIMARY KEY,parent TEXT REFERENCES runs(id),actor TEXT,name TEXT,version TEXT,
              signature TEXT,state TEXT,result TEXT,cancel INTEGER DEFAULT 0);
            CREATE TABLE IF NOT EXISTS effects(
              run TEXT REFERENCES runs(id),step TEXT,signature TEXT,operation TEXT,
              state TEXT,response TEXT,PRIMARY KEY(run,step));
            CREATE TABLE IF NOT EXISTS events(
              seq INTEGER PRIMARY KEY AUTOINCREMENT,run TEXT,body TEXT,chain TEXT);
            CREATE TRIGGER IF NOT EXISTS immutable BEFORE UPDATE ON events
              BEGIN SELECT RAISE(ABORT,'append only'); END;
            CREATE TRIGGER IF NOT EXISTS keep BEFORE DELETE ON events
              BEGIN SELECT RAISE(ABORT,'append only'); END;
            CREATE INDEX IF NOT EXISTS history_index ON events(run,seq);
            """)

    @contextmanager
    def transaction(self):
        with closing(sqlite3.connect(self.folder / "runs.sqlite3")) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("BEGIN IMMEDIATE")
            yield db

    @contextmanager
    def exclusive(self, key):
        name = digest(key)
        if len(str(self.folder)) > 150:
            name = name[:32]
        with closing(sqlite3.connect(self.folder / (name + ".lock"), timeout=0)) as lock:
            try:
                lock.execute("BEGIN IMMEDIATE")
            except sqlite3.OperationalError as exc:
                raise OnHold("実行中です") from exc
            yield

    @staticmethod
    def log(db, key, kind, **data):
        prev = db.execute(
            "SELECT chain FROM events WHERE run=? ORDER BY seq DESC LIMIT 1", (key,)
        ).fetchone()
        body = encode(dict(kind=kind, **data))
        chain = digest([key, prev[0] if prev else "", body])
        db.execute("INSERT INTO events(run,body,chain) VALUES(?,?,?)", (key, body, chain))

    @staticmethod
    def history(db, key):
        chain = ""
        entries = []
        for row in db.execute("SELECT body,chain FROM events WHERE run=? ORDER BY seq", (key,)):
            chain = digest([key, chain, row["body"]])
            if row["chain"] != chain:
                raise ValueError("履歴が一致しません")
            entries.append(json.loads(row["body"]))
        return entries

    @staticmethod
    def row(db, key):
        row = db.execute("SELECT * FROM runs WHERE id=?", (key,)).fetchone()
        if not row:
            raise ValueError("未知の実行ID")
        return row

    def begin(self, key, parent, actor, name, version, inputs, release):
        from .continuity import selection_for

        # A different source is a different request, even if the text is identical.
        signature = [parent, actor, name, version, inputs, release]
        source = selection_for(key)
        if source is not None:
            signature.append(source)
        sig = digest(signature)
        with self.transaction() as db:
            old = db.execute("SELECT * FROM runs WHERE id=?", (key,)).fetchone()
            if old:
                if old["signature"] != sig:
                    raise OnHold("実行主体・入力・定義版の不一致")
                history = self.history(db, key)
                if old["state"] in FINAL:
                    data = json.loads(old["result"])
                    if history[-1].get("hash") != digest(data):
                        raise OnHold("保存結果の改変")
                    return data
                if old["cancel"]:
                    raise OnHold("取消処理中")
            else:
                if parent and self.row(db, parent)["cancel"]:
                    raise OnHold("親が取消処理中")
                db.execute(
                    "INSERT INTO runs VALUES(?,?,?,?,?,?,'running',NULL,0)",
                    (key, parent, actor, name, version, sig),
                )
            db.execute("UPDATE runs SET state='running' WHERE id=?", (key,))
            self.log(
                db,
                key,
                "begin",
                signature=sig,
                release=release,
                job=inputs.get("job") if name == "wait" else None,
            )

    def finish(self, key, result):
        with self.transaction() as db:
            row = self.row(db, key)
            if row["cancel"]:
                return {"state": "cancelled" if row["state"] == "cancelled" else "cancel_requested"}
            db.execute(
                "UPDATE runs SET state=?,result=? WHERE id=?",
                (result["state"], encode(result), key),
            )
            self.log(db, key, "return", hash=digest(result), state=result["state"])
        return result

    def reserve(self, key, step, op, params):
        sig = digest([op, params])
        with self.transaction() as db:
            if self.row(db, key)["cancel"] and op not in ("stop", "settle"):
                raise OnHold("取消処理中")
            item = db.execute(
                "SELECT * FROM effects WHERE run=? AND step=?", (key, step)
            ).fetchone()
            if item:
                if item["signature"] != sig:
                    raise OnHold("操作の入力が変化しました")
                if item["state"] == "done":
                    result = json.loads(item["response"])
                    last = next(e for e in reversed(self.history(db, key)) if e.get("step") == step)
                    if last.get("hash") != digest([sig, result]):
                        raise OnHold("操作結果が一致しません")
                    return result
                if item["state"] == "unknown":
                    raise Unknown(step)
                db.execute("UPDATE effects SET state='unknown' WHERE run=? AND step=?", (key, step))
            else:
                db.execute(
                    "INSERT INTO effects VALUES(?,?,?,?,'unknown',NULL)", (key, step, sig, op)
                )
            self.log(db, key, "reserved", step=step, operation=op, signature=sig)

    def log_interruption(self, key, step):
        with self.transaction() as db:
            self.log(db, key, "acp_status_requested", step=step)

    def resolve(self, key, step, value, evidence):
        with self.transaction() as db:
            row = db.execute(
                "SELECT * FROM effects WHERE run=? AND step=? AND state='unknown'", (key, step)
            ).fetchone()
            if not row:
                raise ValueError("未照合の操作がありません")
            if value is not None and not isinstance(value, dict):
                raise ValueError("応答は辞書で指定します")
            state = "retry" if value is None else "done"
            db.execute(
                "UPDATE effects SET state=?,response=? WHERE run=? AND step=?",
                (state, encode(value), key, step),
            )
            self.log(
                db, key, state, step=step, evidence=evidence, hash=digest([row["signature"], value])
            )
            if not db.execute(
                "SELECT 1 FROM effects WHERE run=? AND state='unknown'", (key,)
            ).fetchone():
                db.execute(
                    "UPDATE runs SET state='held' WHERE id=? AND state='unknown' AND cancel=0",
                    (key,),
                )


class Unknown(Exception):
    """The side effect may already have occurred."""
