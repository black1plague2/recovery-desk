"""SQLite event log, enrol list and alerts (stdlib sqlite3)."""
import re
import secrets
import sqlite3
import threading
import uuid
from datetime import datetime, timezone

from .stages import Stage


def norm_phone(p) -> str:
    digits = "".join(ch for ch in str(p or "") if ch.isdigit())
    return digits[-10:]


_DEVA_DIGITS = str.maketrans("०१२३४५६७८९", "0123456789")
_CODE_RE = re.compile(r"^(?:START[\s:,-]+)?([A-Z]+)[\s_-]*([0-9]+)$")


def norm_code(raw) -> str:
    s = str(raw or "").translate(_DEVA_DIGITS).strip().upper()
    m = _CODE_RE.match(s)
    return f"{m.group(1)} {m.group(2)}" if m else s


SCHEMA = """
create table if not exists enrol (
  code text primary key, name text, phone text, eye text, surgery_date text,
  language text, age text, stage text, consent integer default 0, opted_out integer default 0);
create table if not exists events (
  id integer primary key autoincrement, ts text, phone text, kind text,
  level text, rule_id text, detail text);
create table if not exists alerts (
  id text primary key, phone text, created_at text, acked_at text, rule_id text, summary text);
create table if not exists calls (
  id text primary key, provider_id text, phone text, started_at text, outcome text, ended_at text);
create table if not exists nurse_calls (
  id text primary key, alert_id text, nurse_phone text, step integer, started_at text,
  outcome text, ended_at text, provider_id text);
"""


class Store:
    def __init__(self, path=":memory:", clock=None):
        self.clock = clock or (lambda: datetime.now(timezone.utc))  # tests pass a fixed clock
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.lock = threading.Lock()
        with self.lock:
            self.db.executescript(SCHEMA)
            columns = {r["name"] for r in self.db.execute("pragma table_info(alerts)")}
            if "summary" not in columns:
                self.db.execute("alter table alerts add column summary text")
            self.db.commit()

    def _run(self, sql, args=()):
        with self.lock:
            cur = self.db.execute(sql, args)
            self.db.commit()
            return cur

    def _now(self):
        return self.clock().astimezone(timezone.utc).isoformat(timespec="seconds")

    # enrol list
    def add_enrol(self, code, name, phone, eye, surgery_date, language, age=None):
        self._run("insert or replace into enrol values (?,?,?,?,?,?,?,?,0,0)",
                  (norm_code(code), name, norm_phone(phone), eye, surgery_date,
                   language, age, None))

    def enrol(self, code, phone):
        """Bind a code to the WhatsApp phone. None if unknown or bound to another phone."""
        code, p = norm_code(code), norm_phone(phone)
        row = self._run("select * from enrol where code=?", (code,)).fetchone()
        if not row or not p:
            return None
        if row["stage"] is not None and row["phone"] != p:
            return None  # already enrolled by someone else
        stage = row["stage"] or Stage.ENROLLED.value
        self._run("update enrol set phone=?, stage=?, consent=1, opted_out=0 where code=?", (p, stage, code))
        return self.get_by_phone(p)

    def get_by_code(self, code):
        row = self._run("select * from enrol where code=?", (norm_code(code),)).fetchone()
        return dict(row) if row else None

    def get_by_phone(self, phone):
        row = self._run("select * from enrol where phone=? and stage is not null",
                        (norm_phone(phone),)).fetchone()
        return dict(row) if row else None

    def set_stage(self, phone, stage):
        self._run("update enrol set stage=? where phone=? and stage is not null",
                  (Stage(stage).value, norm_phone(phone)))

    def opt_out(self, phone):
        self._run("update enrol set opted_out=1 where phone=?", (norm_phone(phone),))

    def is_opted_out(self, phone):
        r = self.get_by_phone(phone)
        return bool(r and r["opted_out"])

    def restore_enrol(self, code, phone, stage, language, opted_out):
        code, phone = norm_code(code), norm_phone(phone)
        with self.lock:
            row = self.db.execute("select * from enrol where code=?", (code,)).fetchone()
            if not row:
                return "unknown"
            if not phone:
                return "invalid"
            if row["stage"] is not None and row["phone"] != phone:
                return "conflict"
            try:
                stage = Stage(stage).value
            except (ValueError, TypeError):
                stage = row["stage"] or Stage.ENROLLED.value
            stopped = bool(row["opted_out"] or opted_out)
            self.db.execute("update enrol set phone=?, stage=?, language=?, consent=?, opted_out=? where code=?",
                            (phone, stage, language or row["language"], not stopped, stopped, code))
            self.db.commit()
        return "restored"

    # event log
    def log_event(self, phone, kind, level=None, rule_id=None, detail=None):
        self._run("insert into events (ts,phone,kind,level,rule_id,detail) values (?,?,?,?,?,?)",
                  (self._now(), norm_phone(phone), kind, level, rule_id, detail))

    def events(self):
        return [dict(r) for r in self._run("select * from events order by id").fetchall()]

    # alerts
    def create_alert(self, phone, rule_id=None, summary=None, alert_id=None):
        alert_id = alert_id or secrets.token_urlsafe(12)
        self._run("insert into alerts (id,phone,created_at,rule_id,summary) values (?,?,?,?,?)",
                  (alert_id, norm_phone(phone), self._now(), rule_id, summary))
        return alert_id

    def ack(self, alert_id):
        cur = self._run("update alerts set acked_at=? where id=? and acked_at is null",
                        (self._now(), alert_id))
        if cur.rowcount:
            return True
        return self._run("select 1 from alerts where id=?", (alert_id,)).fetchone() is not None

    def alert(self, alert_id):
        r = self._run("select * from alerts where id=?", (alert_id,)).fetchone()
        return dict(r) if r else None

    def alerts(self):
        return [dict(r) for r in self._run("select * from alerts order by created_at").fetchall()]

    def open_alerts(self, phone):
        """Unacknowledged alerts of one family, oldest first; none when the phone is unknown."""
        p = norm_phone(phone)
        return [a for a in self.alerts() if p and a["phone"] == p and not a["acked_at"]]

    # people who can be called: enrolled and bound to a phone
    def active_patients(self):
        return [dict(r) for r in self._run(
            "select * from enrol where stage is not null and phone is not null and phone != ''").fetchall()]

    # calls
    def add_call(self, provider_id, phone, outcome=None):
        """Every attempt gets its own local id; the provider's id is kept apart. outcome None means the call is
        running; "unreached" is the marker that hands a patient to the nurse. Returns the local id."""
        now = self._now()
        local = uuid.uuid4().hex
        self._run("insert into calls (id,provider_id,phone,started_at,outcome,ended_at) values (?,?,?,?,?,?)",
                  (local, provider_id, norm_phone(phone), now, outcome, now if outcome else None))
        return local

    def find_call(self, call_id):
        return self._find_call("calls", call_id)

    def _find_call(self, table, call_id):
        row = self._run(f"select * from {table} where provider_id=? or id=? order by rowid desc limit 1",
                        (str(call_id), str(call_id))).fetchone()
        return dict(row) if row else None

    def finish_call(self, phone, outcome, call_id=None, settle=None):
        """Apply a result. A known call id wins, else the newest running call for the phone. settle(row) may
        replace the outcome once the row is known (it must not call back into the store).
        Returns "applied", "duplicate" (that call already has a result) or "unmatched"."""
        result, _ = self._finish_call("calls", "phone", phone, outcome, call_id, fallback=True, settle=settle)
        return result

    def _finish_call(self, table, phone_column, phone, outcome, call_id, fallback=False, settle=None):
        with self.lock:
            row = None
            if call_id:
                row = self.db.execute(f"select * from {table} where provider_id=? or id=? order by rowid desc limit 1",
                                      (str(call_id), str(call_id))).fetchone()
            if row is None and (not call_id or fallback):
                row = self.db.execute(f"select * from {table} where {phone_column}=? and outcome is null "
                                      "order by started_at desc, rowid desc limit 1", (norm_phone(phone),)).fetchone()
            if row is None:
                return "unmatched", None
            row = dict(row)
            if row["outcome"] is not None:
                return "duplicate", row
            if settle:
                outcome = settle(row)
            self.db.execute(f"update {table} set outcome=?, ended_at=? where id=?", (outcome, self._now(), row["id"]))
            self.db.commit()
            return "applied", row

    def calls(self):
        return [dict(r) for r in self._run("select * from calls order by started_at, rowid").fetchall()]

    def add_nurse_call(self, provider_id, alert_id, nurse_phone, step):
        local = uuid.uuid4().hex
        self._run("insert into nurse_calls (id,alert_id,nurse_phone,step,started_at,provider_id) values (?,?,?,?,?,?)",
                  (local, alert_id, norm_phone(nurse_phone), step, self._now(), provider_id))
        return local

    def find_nurse_call(self, call_id):
        return self._find_call("nurse_calls", call_id)

    def finish_nurse_call(self, phone, outcome, call_id=None):
        return self._finish_call("nurse_calls", "nurse_phone", phone, outcome, call_id, fallback=True)

    def nurse_calls(self):
        return [dict(r) for r in self._run("select * from nurse_calls order by started_at, rowid").fetchall()]
