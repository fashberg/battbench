"""SQLite storage: chargers, every sample, every session (charging task) with phases and result,
batteries and models."""
import datetime
import glob
import gzip
import itertools
import json
import os
import shutil
import sqlite3
import statistics
import time
from typing import List

from .device import N8_MODES, Sample
from .model import (ABORTED, CONTACT_LOST, DISCHARGE, FINISHED, GAP_SECS, GRADES, MIN_SECS, PHASE_MIN_MA, REMOVED,
                    RUNNING, Phase, Session, Tracker, average_currents, discharge_curve)

# Backups: gzip copies next to the database, on exit and every `hours` (0 = only on exit). Kept: the newest `keep`,
# plus the newest one of each of the last `daily` days, `weekly` weeks and `monthly` months (settings in the app).
BACKUP_DEFAULTS = {'hours': 12, 'keep': 10, 'daily': 20, 'weekly': 8, 'monthly': 24}
BACKUP_GLOB = '-????????-??????.gz'
SAMPLE_SECS = 10          # at most one stored / plotted reading per slot in this many seconds


def _direction(ma):
    return (ma >= PHASE_MIN_MA) - (ma <= -PHASE_MIN_MA)


class SampleThinner:
    """Decides which readings are stored: at most one per slot every SAMPLE_SECS. A change of mode, current
    direction, chemistry, size or empty / occupied is always stored, together with the reading just before it
    and the last one under load before it, so sessions and phases rebuilt from the database (resume) keep their exact limits. Idle empty slots are
    stored only once.
    Pulsed charging (the A4 Air pauses every few seconds, 0 mA) is no change of direction, like in the phase
    detection; a pause reading is stored only if there was no reading under load for 3 x SAMPLE_SECS, so the
    curves show the values under load instead of a zigzag."""

    def __init__(self, secs=SAMPLE_SECS):
        self.secs = secs
        self.stored = {}          # key -> (t, state) of the last stored reading
        self.pending = {}         # key -> newest reading not stored yet
        self.loaded = {}          # key -> newest reading under load not stored yet (end of a phase)

    def keep(self, key, item, t, mode, ma, empty=False, extra=()):
        """The items to store now for this new one (none, it, or the one before and it)."""
        last = self.stored.get(key)
        d = _direction(ma)
        sticky = d if d or last is None else last[1][1]          # a pause keeps the direction
        state = (mode, sticky, empty) + tuple(extra)
        changed = last is None or state != last[1]
        if not changed:
            age = t - last[0]
            if empty or age < self.secs or (d == 0 and sticky != 0 and age < 3 * self.secs):
                self.pending[key] = None if empty else item
                if d:
                    self.loaded[key] = item
                return []
        prev, loaded = self.pending.pop(key, None), self.loaded.pop(key, None)
        self.stored[key] = (t, state)
        if not changed:
            return [item]
        return [x for x in (loaded, prev if prev is not loaded else None) if x is not None] + [item]

    def add(self, s: Sample) -> List[Sample]:
        return self.keep((s.dev, s.slot), s, s.t, s.mode, s.ma, s.empty, (s.chem, s.size))

    def flush(self):
        """Items held back (on exit): the last values of every slot."""
        out = [s for s in self.pending.values() if s is not None]
        self.pending.clear()
        self.loaded.clear()
        return out


def thin_rows(rows, secs=SAMPLE_SECS):
    """Rows (t, mv, ma, res, mah, temp, mode) in time order thinned like SampleThinner (for the chart); the last
    row is always kept."""
    th, out = SampleThinner(secs), []
    for r in rows:
        out += th.keep(None, r, r[0], r[6], r[2])
    return out + th.flush()


def write_backup(path, checkpoint=False):
    """Save a gzip copy next to the database (<file>-YYYYMMDD-HHMMSS.gz) and return its path. Own connection and the
    SQLite backup API: a consistent copy even while the app keeps writing. checkpoint: first fold the write-ahead log
    into the database file (on exit)."""
    con = sqlite3.connect(path, timeout=10)
    target = f"{path}-{time.strftime('%Y%m%d-%H%M%S')}.gz"
    tmp = target + '.tmp'
    try:
        if checkpoint:
            con.execute('PRAGMA wal_checkpoint(TRUNCATE)')
        out = sqlite3.connect(tmp)
        con.backup(out)
        out.close()
    finally:
        con.close()
    with open(tmp, 'rb') as src, gzip.open(target + '.part', 'wb', compresslevel=6) as dst:
        shutil.copyfileobj(src, dst, 1 << 20)
    os.replace(target + '.part', target)
    os.remove(tmp)
    return target


def backup_files(path):
    """The backups of the database, newest first: [(time, file)]."""
    out = []
    for f in glob.glob(glob.escape(path) + BACKUP_GLOB):
        try:
            out.append((datetime.datetime.strptime(f[-18:-3], '%Y%m%d-%H%M%S'), f))
        except ValueError:
            pass
    return sorted(out, reverse=True)


def prune_backups(path, keep=BACKUP_DEFAULTS['keep'], daily=BACKUP_DEFAULTS['daily'],
                  weekly=BACKUP_DEFAULTS['weekly'], monthly=BACKUP_DEFAULTS['monthly']):
    """Delete the backups no rule keeps: the newest `keep`, and the newest one of each of the last `daily` days,
    `weekly` (ISO) weeks and `monthly` months that have a backup. Returns the deleted files."""
    files = backup_files(path)
    kept = {f for _t, f in files[:keep]}
    for n, period in ((daily, lambda t: t.date()), (weekly, lambda t: t.isocalendar()[:2]),
                      (monthly, lambda t: (t.year, t.month))):
        seen = set()
        for t, f in files:                                  # newest first: the first of a period is its newest
            if period(t) not in seen:
                if len(seen) >= n:
                    break
                seen.add(period(t))
                kept.add(f)
    gone = [f for _t, f in files if f not in kept]
    for f in gone:
        os.remove(f)
    return gone


def close_and_backup(path, policy=None):
    """On exit: fold the write-ahead log into the database file, save a backup and delete the old ones the policy
    (BACKUP_DEFAULTS keys) doesn't keep. Returns the backup's path."""
    p = {**BACKUP_DEFAULTS, **(policy or {})}
    target = write_backup(path, checkpoint=True)
    prune_backups(path, p['keep'], p['daily'], p['weekly'], p['monthly'])
    return target


SCHEMA = """
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS samples (
  t REAL, slot INTEGER, mode INTEGER, mode_str TEXT, chem TEXT, size TEXT,
  mv INTEGER, ma INTEGER, res INTEGER, mah INTEGER, secs INTEGER,
  temp INTEGER, itemp INTEGER, progress INTEGER, power INTEGER, energy INTEGER, raw TEXT,
  dev INTEGER DEFAULT 1, PRIMARY KEY (dev, slot, t));
CREATE TABLE IF NOT EXISTS sessions (
  id INTEGER PRIMARY KEY, slot INTEGER, start REAL, end REAL, task TEXT, chem TEXT, size TEXT,
  status TEXT, nominal INTEGER, label TEXT DEFAULT '',
  discharge_mah INTEGER, charge_mah INTEGER, res_first INTEGER, res_min INTEGER, res_last INTEGER,
  temp_max INTEGER, grade TEXT, note TEXT, battery_id INTEGER, dev INTEGER DEFAULT 1);
CREATE TABLE IF NOT EXISTS devices (
  id INTEGER PRIMARY KEY, key TEXT UNIQUE, model TEXT, name TEXT, slots INTEGER, version TEXT DEFAULT '',
  last_seen REAL);
CREATE TABLE IF NOT EXISTS phases (
  session_id INTEGER, idx INTEGER, kind TEXT, start REAL, end REAL, mah INTEGER,
  mv_start INTEGER, mv_end INTEGER, PRIMARY KEY (session_id, idx));
CREATE TABLE IF NOT EXISTS batteries (
  id INTEGER PRIMARY KEY, name TEXT, maker TEXT DEFAULT '', capacity INTEGER DEFAULT 0, type TEXT DEFAULT '',
  description TEXT DEFAULT '', created REAL, model_id INTEGER);
CREATE TABLE IF NOT EXISTS models (
  id INTEGER PRIMARY KEY, maker TEXT, name TEXT, type TEXT DEFAULT '', capacity INTEGER DEFAULT 0,
  note TEXT DEFAULT '', UNIQUE (maker, name));
CREATE TABLE IF NOT EXISTS imported (file TEXT PRIMARY KEY, at REAL, size INTEGER, rows INTEGER);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS profiles (id INTEGER PRIMARY KEY, name TEXT, data TEXT);
CREATE TABLE IF NOT EXISTS history (dev INTEGER, slot INTEGER, t REAL, mv INTEGER, PRIMARY KEY (dev, slot, t));
"""
SESSION_FIELDS = ['id', 'slot', 'start', 'end', 'task', 'chem', 'size', 'status', 'nominal', 'label',
                  'discharge_mah', 'charge_mah', 'res_min', 'temp_max', 'grade', 'note', 'battery_id',
                  'battery_name', 'dev', 'dev_name', 'battery_deleted', 'deleted', 'res_first', 'res_last',
                  'v_start', 'v_mid', 'early_drop', 'res_est', 'ohi', 'stop_reason', 'avg_charge_ma',
                  'avg_discharge_ma', 'profile', 'battery_maker', 'battery_capacity', 'battery_type']
SESSION_SELECT = ('SELECT s.id, s.slot, s.start, s.end, s.task, s.chem, s.size, s.status, s.nominal, s.label, '
                  's.discharge_mah, s.charge_mah, s.res_min, s.temp_max, s.grade, s.note, s.battery_id, b.name, '
                  's.dev, d.name, b.deleted IS NOT NULL, s.deleted, s.res_first, s.res_last, '
                  's.v_start, s.v_mid, s.early_drop, s.res_est, s.ohi, s.stop_reason, s.avg_charge_ma, '
                  's.avg_discharge_ma, s.profile, b.maker, b.capacity, b.type '
                  'FROM sessions s LEFT JOIN batteries b ON b.id = s.battery_id LEFT JOIN devices d ON d.id = s.dev')
DEVICE_FIELDS = ['id', 'key', 'model', 'name', 'slots', 'version', 'last_seen', 'alt_key']
LEGACY_N8 = 'NXHOSTP-legacy'      # data recorded before chargers were told apart
BATTERY_FIELDS = ['id', 'name', 'maker', 'capacity', 'type', 'description', 'model_id']
MODEL_FIELDS = ['id', 'maker', 'name', 'type', 'capacity', 'note']
LSD_AA, LSD_AAA = 'NiMH LSD AA (eneloop type)', 'NiMH LSD AAA (eneloop type)'
# Starting list, written once into an empty `models` table (editable in the app, tab "Modelle").
# Capacity = rated capacity of the cell (where typ. and min. are printed: the minimum value).
DEFAULT_MODELS = [
    ('Panasonic', 'eneloop AA', LSD_AA, 1900), ('Panasonic', 'eneloop AAA', LSD_AAA, 750),
    ('Panasonic', 'eneloop pro AA', LSD_AA, 2500), ('Panasonic', 'eneloop pro AAA', LSD_AAA, 930),
    ('Panasonic', 'eneloop lite AA', LSD_AA, 950), ('Panasonic', 'eneloop lite AAA', LSD_AAA, 550),
    ('IKEA', 'LADDA AA 2450', LSD_AA, 2450), ('IKEA', 'LADDA AA 1900', LSD_AA, 1900),
    ('IKEA', 'LADDA AAA 900', LSD_AAA, 900), ('IKEA', 'LADDA AAA 750', LSD_AAA, 750),
    ('Fujitsu', 'HR-3UTC AA (white)', LSD_AA, 1900), ('Fujitsu', 'HR-3UTHC AA (black)', LSD_AA, 2450),
    ('Fujitsu', 'HR-4UTC AAA (white)', LSD_AAA, 750), ('Fujitsu', 'HR-4UTHC AAA (black)', LSD_AAA, 900),
    ('Ansmann', 'maxE plus AA 2100', LSD_AA, 2000), ('Ansmann', 'maxE plus AAA 800', LSD_AAA, 750),
    ('Ansmann', 'AA 2850', 'NiMH AA', 2650), ('Ansmann', 'AA 2500', 'NiMH AA', 2400),
    ('Ansmann', 'AAA 1100', 'NiMH AAA', 1050),
    ('Varta', 'Recharge Accu Power AA 2100', LSD_AA, 2100), ('Varta', 'Recharge Accu Power AA 2600', LSD_AA, 2600),
    ('Varta', 'Recharge Accu Power AAA 800', LSD_AAA, 800),
    ('Varta', 'Recharge Accu Power AAA 1000', LSD_AAA, 1000),
    ('GP', 'ReCyko AA 2100', LSD_AA, 2000), ('GP', 'ReCyko AA 2600', LSD_AA, 2500),
    ('GP', 'ReCyko AAA 850', LSD_AAA, 800), ('GP', 'ReCyko AAA 950', LSD_AAA, 900),
    ('Duracell', 'Recharge Ultra AA 2500', LSD_AA, 2400), ('Duracell', 'Recharge Ultra AAA 900', LSD_AAA, 850),
    ('Duracell', 'Recharge Plus AA 1300', LSD_AA, 1300), ('Duracell', 'Recharge Plus AAA 750', LSD_AAA, 700),
    ('Amazon Basics', 'AA 2000', LSD_AA, 1900), ('Amazon Basics', 'AA 2400 (High Capacity)', LSD_AA, 2400),
    ('Amazon Basics', 'AAA 800', LSD_AAA, 750), ('Amazon Basics', 'AAA 850 (High Capacity)', LSD_AAA, 850),
    ('EBL', 'AA 2800', 'NiMH AA', 2800), ('EBL', 'AAA 1100', 'NiMH AAA', 1100),
    ('Samsung', 'INR18650-25R', 'Li-Ion 18650', 2500), ('Samsung', 'INR18650-30Q', 'Li-Ion 18650', 3000),
    ('Samsung', 'INR18650-35E', 'Li-Ion 18650', 3500), ('Samsung', 'INR21700-40T', 'Li-Ion 21700', 4000),
    ('Samsung', 'INR21700-50E', 'Li-Ion 21700', 5000), ('LG', 'INR18650-MJ1', 'Li-Ion 18650', 3500),
    ('Sony/Murata', 'US18650VTC6', 'Li-Ion 18650', 3000), ('Molicel', 'INR18650-P28A', 'Li-Ion 18650', 2800),
    ('Molicel', 'INR21700-P42A', 'Li-Ion 21700', 4200),
]
COLS = ('t', 'slot', 'mode', 'mode_str', 'chem', 'size', 'mv', 'ma', 'res', 'mah', 'secs',
        'temp', 'itemp', 'progress', 'power', 'energy', 'raw', 'dev')
COMPRESSED = '1m'         # 'raw' of a reading that stands for one minute (compress_samples)
COMPRESS_AFTER = 14 * 86400


class DB:
    def __init__(self, path):
        self.path = path
        self.con = sqlite3.connect(path, check_same_thread=False)
        self.con.executescript(SCHEMA)
        cols = [r[1] for r in self.con.execute('PRAGMA table_info(sessions)')]
        if 'battery_id' not in cols:                          # older database
            self.con.execute('ALTER TABLE sessions ADD COLUMN battery_id INTEGER')
        if 'dev' not in cols:                                 # before multi-charger support: all N8
            self.con.execute('ALTER TABLE sessions ADD COLUMN dev INTEGER DEFAULT 1')
        if 'dev' not in [r[1] for r in self.con.execute('PRAGMA table_info(samples)')]:
            self.con.executescript('''
                ALTER TABLE samples RENAME TO samples_old;
                CREATE TABLE samples (
                  t REAL, slot INTEGER, mode INTEGER, mode_str TEXT, chem TEXT, size TEXT,
                  mv INTEGER, ma INTEGER, res INTEGER, mah INTEGER, secs INTEGER,
                  temp INTEGER, itemp INTEGER, progress INTEGER, power INTEGER, energy INTEGER, raw TEXT,
                  dev INTEGER DEFAULT 1, PRIMARY KEY (dev, slot, t));
                INSERT INTO samples SELECT *, 1 FROM samples_old;
                DROP TABLE samples_old;''')
        if 'alt_key' not in [r[1] for r in self.con.execute('PRAGMA table_info(devices)')]:
            self.con.execute('ALTER TABLE devices ADD COLUMN alt_key TEXT')
        if (self.con.execute('SELECT COUNT(*) FROM devices').fetchone()[0] == 0 and
                self.con.execute('SELECT COUNT(*) FROM sessions').fetchone()[0]):
            self.con.execute("INSERT INTO devices VALUES (1, ?, 'NXHOSTP', 'N8', 8, '', NULL)", (LEGACY_N8,))
        if 'model_id' not in [r[1] for r in self.con.execute('PRAGMA table_info(batteries)')]:
            self.con.execute('ALTER TABLE batteries ADD COLUMN model_id INTEGER')
        if self.con.execute('PRAGMA user_version').fetchone()[0] < 1:
            self._n8_size_fix()
            self.con.execute('PRAGMA user_version = 1')
        if self.con.execute('PRAGMA user_version').fetchone()[0] < 2:
            self._n8_activation_fix()
            self.con.execute('PRAGMA user_version = 2')
        if self.con.execute('PRAGMA user_version').fetchone()[0] < 3:
            self._drop_short_sessions()
            self.con.execute('PRAGMA user_version = 3')
        if self.con.execute('PRAGMA user_version').fetchone()[0] < 4:
            self._english_values()
            self.con.execute('PRAGMA user_version = 4')
        if self.con.execute('PRAGMA user_version').fetchone()[0] < 5:
            self._soft_delete()
            self.con.execute('PRAGMA user_version = 5')
        if self.con.execute('PRAGMA user_version').fetchone()[0] < 6:
            self._soft_delete('sessions')
            self.con.execute('PRAGMA user_version = 6')
        if self.con.execute('PRAGMA user_version').fetchone()[0] < 8:
            self.thin_samples()
            self.con.execute('PRAGMA user_version = 8')
        if self.con.execute('PRAGMA user_version').fetchone()[0] < 10:
            self._rerate_all()
            self.con.execute('PRAGMA user_version = 10')
        if self.con.execute('PRAGMA user_version').fetchone()[0] < 11:
            self._health_columns()
            self.con.execute('PRAGMA user_version = 11')
        if self.con.execute('PRAGMA user_version').fetchone()[0] < 12:
            self._ohi_column()
            self.con.execute('PRAGMA user_version = 12')
        if self.con.execute('PRAGMA user_version').fetchone()[0] < 13:
            self._stop_reason_column()
            self.con.execute('PRAGMA user_version = 13')
        if self.con.execute('PRAGMA user_version').fetchone()[0] < 14:
            self._skyrc_stops()
            self.con.execute('PRAGMA user_version = 14')
        if self.con.execute('PRAGMA user_version').fetchone()[0] < 15:
            self._currents_profile_columns()
            self.con.execute('PRAGMA user_version = 15')
        if not self.con.execute('SELECT COUNT(*) FROM models').fetchone()[0]:
            self.con.executemany('INSERT INTO models (maker,name,type,capacity) VALUES (?,?,?,?)', DEFAULT_MODELS)
        self.con.commit()

    def _n8_size_fix(self):
        """The N8 does not tell AA from AAA; older data called every cell "AA" and rated it against
        2000 mAh. Rename to "AA/AAA"; sessions with that automatic 2000 mAh and no battery lose the
        nominal capacity and are rated anew (a battery or a typed nominal capacity is needed now)."""
        n8 = "(SELECT id FROM devices WHERE model='NXHOSTP')"
        self.con.execute(f"UPDATE samples SET size='AA/AAA' WHERE size='AA' AND dev IN {n8}")
        ids = [r[0] for r in self.con.execute(f"SELECT id FROM sessions WHERE size='AA' AND dev IN {n8}")]
        for sid in ids:
            self.con.execute("UPDATE sessions SET size='AA/AAA', nominal = CASE WHEN battery_id IS NULL "
                             "AND nominal = 2000 THEN 0 ELSE nominal END WHERE id=?", (sid,))
        for sid in ids:
            self.rerate(sid)

    def _n8_activation_fix(self):
        """The N8 reports activation as mode 9/10 (cycle on other chargers); older data was stored that way.
        (Task names were German then; _english_values translates them afterwards.)"""
        n8 = "(SELECT id FROM devices WHERE model IN ('NXHOSTP', 'NXHOST'))"
        for old, (new, text) in N8_MODES.items():
            self.con.execute(f"UPDATE samples SET mode=?, mode_str=? WHERE mode=? AND dev IN {n8}", (new, text, old))
        self.con.execute(f"UPDATE sessions SET task='Aktivierung' WHERE task='Zyklus' AND dev IN {n8}")

    def _drop_short_sessions(self):
        """Sessions shorter than MIN_SECS (an empty A4 Air slot probing showed up as a full cell) are no longer
        stored; remove the old ones unless the user gave them a battery or label. Their samples stay."""
        short = f"SELECT id FROM sessions WHERE end - start < {MIN_SECS} AND battery_id IS NULL AND COALESCE(label, '') = ''"
        self.con.execute(f'DELETE FROM phases WHERE session_id IN ({short})')
        self.con.execute(f'DELETE FROM sessions WHERE id IN ({short})')

    OLD_VALUES = {
        ('sessions', 'task'): {'Laden': 'charge', 'Entladen': 'discharge', 'Lagern': 'storage', 'Zyklus': 'cycle',
                               'Analyse': 'analysis', 'Aktivierung': 'activation'},
        ('sessions', 'status'): {'läuft': 'running', 'fertig': 'done', 'entnommen': 'removed',
                                 'abgebrochen': 'aborted'},
        ('sessions', 'grade'): {'sehr gut': 'very good', 'gut': 'good', 'mäßig': 'fair', 'verbraucht': 'worn out',
                                'verdächtig': 'suspicious'},
        ('phases', 'kind'): {'Laden': 'charge', 'Entladen': 'discharge'},
        ('models', 'type'): {'NiMH LSD AA (Eneloop o. ä.)': LSD_AA, 'NiMH LSD AAA (Eneloop o. ä.)': LSD_AAA,
                             'Sonstiges': 'Other'},
        ('batteries', 'type'): {'NiMH LSD AA (Eneloop o. ä.)': LSD_AA, 'NiMH LSD AAA (Eneloop o. ä.)': LSD_AAA,
                                'Sonstiges': 'Other'},
        ('models', 'name'): {'HR-3UTC AA (weiß)': 'HR-3UTC AA (white)', 'HR-3UTHC AA (schwarz)': 'HR-3UTHC AA (black)',
                             'HR-4UTC AAA (weiß)': 'HR-4UTC AAA (white)',
                             'HR-4UTHC AAA (schwarz)': 'HR-4UTHC AAA (black)'},
    }

    def thin_samples(self):
        """Version 8: readings stored once a second down to what SampleThinner keeps (one per slot every
        SAMPLE_SECS, every change exact). Compressed readings stay. Returns (readings before, readings after)."""
        n_in = n_out = 0
        keys = self.con.execute('SELECT DISTINCT dev, slot FROM samples').fetchall()
        for dev, slot in keys:
            rows = self.con.execute(f"SELECT {','.join(COLS)} FROM samples WHERE dev=? AND slot=? AND raw IS NOT ? "
                                    'ORDER BY t', (dev, slot, COMPRESSED)).fetchall()
            th = SampleThinner()
            keep = set()
            for r in rows:
                keep.update(s.t for s in th.add(Sample(*r)))
            keep.update(s.t for s in th.flush())
            self.con.executemany('DELETE FROM samples WHERE dev=? AND slot=? AND t=?',
                                 [(dev, slot, r[0]) for r in rows if r[0] not in keep])
            n_in += len(rows)
            n_out += len(keep)
        return n_in, n_out

    def _soft_delete(self, *tables):
        """Batteries and models (version 5) and sessions (version 6) are no longer removed: 'deleted' holds the
        time they were deleted (NULL = in use). Deleted ones are hidden; sessions of a deleted battery stay assigned."""
        for table in tables or ('batteries', 'models'):
            if 'deleted' not in [r[1] for r in self.con.execute(f'PRAGMA table_info({table})')]:
                self.con.execute(f'ALTER TABLE {table} ADD COLUMN deleted REAL')

    def _english_values(self):
        """Up to version 3 task, status, grade and phase were stored as German words (and the default model list
        was German). Now they are stored in English and translated when shown; rating notes are written anew."""
        for (table, col), names in self.OLD_VALUES.items():
            for old, new in names.items():
                self.con.execute(f'UPDATE {table} SET {col}=? WHERE {col}=?', (new, old))
        self.con.execute("UPDATE batteries SET name=(SELECT m.name FROM models m WHERE m.id=batteries.model_id) "
                         "WHERE model_id IS NOT NULL")
        self.con.execute("UPDATE sessions SET task='mode ' || substr(task, 7) WHERE task LIKE 'Modus %'")
        for (sid,) in self.con.execute('SELECT id FROM sessions').fetchall():
            self.rerate(sid, commit=False)

    # ------------------------------------------------------------- samples
    def _open_starts(self):
        """Starts of the sessions a restart has to continue: running ones, and finished ones whose cell was still in
        the slot at the last reading (a finished analysis left in the charger - otherwise the next "done" reading
        would start a new session without battery); plus a session of the same slot cut off by a gap in the data
        during the 24 h before."""
        rows = self.con.execute('SELECT dev, slot, start FROM sessions WHERE status=?', (RUNNING,)).fetchall()
        for dev, slot, start, end in self.con.execute(
                'SELECT s.dev, s.slot, s.start, s.end FROM sessions s WHERE s.status=? AND s.start = '
                '(SELECT MAX(start) FROM sessions WHERE dev=s.dev AND slot=s.slot)', (FINISHED,)).fetchall():
            last = self.con.execute('SELECT t, mode FROM samples WHERE dev=? AND slot=? ORDER BY t DESC LIMIT 1',
                                    (dev, slot)).fetchone()
            if last and last[1] != 0 and last[0] <= end + GAP_SECS:     # still occupied when the app stopped
                rows.append((dev, slot, start))
        cands = []
        for dev, slot, start in rows:
            row = self.con.execute('SELECT MIN(start) FROM sessions WHERE dev=? AND slot=? AND status=? '
                                   'AND end BETWEEN ? AND ?', (dev, slot, ABORTED, start - 86400, start)).fetchone()
            cands += [t for t in (start, row[0]) if t is not None]
        return cands

    def _rebuild_from(self, t0):
        """The readings from t0 rebuild every session that ends after t0 (- GAP_SECS) - of all slots. Widened to
        the start of those sessions, until no further session overlaps (else a session that starts after the widened
        start but ends before the first one would be stored a second time)."""
        while True:
            row = self.con.execute('SELECT MIN(start) FROM sessions WHERE end >= ?', (t0 - GAP_SECS,)).fetchone()
            if row[0] is None or row[0] >= t0:
                return t0
            t0 = row[0]

    def resume_window(self):
        """Start of the readings a restart rebuilds sessions from (see resume), or None: the earliest open session
        (_open_starts), widened by _rebuild_from."""
        cands = self._open_starts()
        return self._rebuild_from(min(cands)) if cands else None

    def compress_cutoff(self, before):
        """Never compress readings a restart rebuilds sessions from: they would come back changed (or, if short,
        not at all)."""
        start = self.resume_window()
        return min(before, start - GAP_SECS) if start is not None else before

    def compress_samples(self, before, progress=None):
        """Readings older than `before` down to one per minute: per charger, slot, minute, mode and current
        direction (so a change from charging to discharging stays exact) one reading with the median of voltage,
        current, internal resistance and temperature and the last value of the counters and states (mAh, time,
        progress, mode). The raw packet is dropped. Sessions, phases and ratings are not touched.
        progress(done, total) is called per charger slot; returning True stops after that slot.
        Returns (readings before, readings after)."""
        idx = {c: i for i, c in enumerate(COLS)}
        cutoff = self.compress_cutoff(before)
        keys = self.con.execute('SELECT DISTINCT dev, slot FROM samples WHERE t < ? AND raw IS NOT ?',
                                (cutoff, COMPRESSED)).fetchall()
        n_in = n_out = 0
        for k, (dev, slot) in enumerate(keys):
            if progress and progress(k, len(keys)):
                break
            rows = self.con.execute(f"SELECT {','.join(COLS)} FROM samples WHERE dev=? AND slot=? AND t < ? "
                                    'AND raw IS NOT ? ORDER BY t', (dev, slot, cutoff, COMPRESSED)).fetchall()
            direction = lambda r: (r[idx['ma']] >= 10) - (r[idx['ma']] <= -10)          # noqa: E731
            new = []
            minute = lambda r: (int(r[0] // 60), r[idx['mode']], direction(r))        # noqa: E731
            for _key, group in itertools.groupby(rows, key=minute):
                group = list(group)
                row = list(group[-1])                   # counters and states: the last reading of the minute
                for c in ('mv', 'ma', 'temp'):
                    row[idx[c]] = int(statistics.median(r[idx[c]] for r in group))
                res = [r[idx['res']] for r in group if r[idx['res']] > 0]
                row[idx['res']] = int(statistics.median(res)) if res else 0
                row[idx['raw']] = COMPRESSED
                new.append(tuple(row))
            self.con.executemany('DELETE FROM samples WHERE dev=? AND slot=? AND t=?',
                                 [(dev, slot, r[0]) for r in rows])
            self.con.executemany(f"INSERT OR REPLACE INTO samples VALUES ({','.join('?' * len(COLS))})", new)
            self.con.commit()
            n_in += len(rows)
            n_out += len(new)
        return n_in, n_out

    # ------------------------------------------------------------- charge profiles (mc5000.Program as JSON)
    def profiles(self):
        """[(id, name, dict)] sorted by name."""
        return [(i, n, json.loads(d or '{}')) for i, n, d in
                self.con.execute('SELECT id, name, data FROM profiles ORDER BY name COLLATE NOCASE, id')]

    def save_profile(self, pid, name, data):
        """pid None = new; returns the id."""
        if pid is None:
            pid = self.con.execute('INSERT INTO profiles (name, data) VALUES (?, ?)',
                                   (name, json.dumps(data))).lastrowid
        else:
            self.con.execute('UPDATE profiles SET name=?, data=? WHERE id=?', (name, json.dumps(data), pid))
        self.con.commit()
        return pid

    def delete_profile(self, pid):
        self.con.execute('DELETE FROM profiles WHERE id=?', (pid,))
        self.con.commit()

    def setting(self, key, default=None):
        """Value stored with the data (e.g. the window layout), as text."""
        row = self.con.execute('SELECT value FROM settings WHERE key=?', (key,)).fetchone()
        return row[0] if row else default

    def set_setting(self, key, value):
        self.con.execute('INSERT OR REPLACE INTO settings VALUES (?, ?)', (key, str(value)))
        self.con.commit()

    def add_samples(self, samples: List[Sample]):
        self.con.executemany(
            f"INSERT OR IGNORE INTO samples VALUES ({','.join('?' * len(COLS))})",
            [tuple(getattr(s, c) for c in COLS) for s in samples])

    def add_history(self, dev, slot, points):
        """Voltages the charger kept itself (MC5000 98) for a time without our own readings: [(t, mV)]. Kept apart
        from the readings: no current, mAh or mode, so sessions and phases never see them."""
        self.con.executemany('INSERT OR REPLACE INTO history VALUES (?, ?, ?, ?)',
                             [(dev, slot, t, mv) for t, mv in points])

    def history(self, dev, slot, t0, t1):
        """(t, mV) from the charger's own voltage curve between t0 and t1 (see add_history)."""
        return self.con.execute('SELECT t, mv FROM history WHERE dev=? AND slot=? AND t BETWEEN ? AND ? ORDER BY t',
                                (dev, slot, t0, t1)).fetchall()

    def samples(self, dev, slot, t0, t1, secs=SAMPLE_SECS):
        """Readings for the chart: (t, mv, ma, res, mah, temp, mode), at most one per `secs` (thin_rows)."""
        cur = self.con.execute(
            'SELECT t, mv, ma, res, mah, temp, mode FROM samples WHERE dev=? AND slot=? AND t BETWEEN ? AND ? '
            'ORDER BY t', (dev, slot, t0, t1))
        return thin_rows(cur.fetchall(), secs) if secs else cur.fetchall()

    # ------------------------------------------------------------- sessions
    def _inherit(self, s: Session):
        """A new session whose cell stayed in the slot since the session before (stopped and started again, next
        task): battery and nominal capacity of that one. Returns the battery id or None."""
        f = s.follows
        while f is not None and f.db_id is None and f.end - f.start < MIN_SECS:
            f = f.follows                     # a false start of a few seconds is never stored: the one before
        if f is None or f.db_id is None:
            return None
        row = self.con.execute('SELECT battery_id, nominal FROM sessions WHERE id=?', (f.db_id,)).fetchone()
        if not row or row[0] is None:
            return None
        s.nominal = row[1] or s.nominal
        return row[0]

    def save_session(self, s: Session):
        planned = None
        if s.db_id is None:
            planned = self._take_plan(s)
            if planned is None:
                planned = self._inherit(s)
        grade, note, ohi = s.rating()
        v_mid = s.v_mid
        if v_mid is None and s.discharge_mah and s.status != RUNNING:
            v_mid = 0                                     # no curve to be had: rate_missing needn't try again
        vals = (s.slot, s.start, s.end, s.task, s.chem, s.size, s.status, s.nominal,
                s.discharge_mah, s.charge_mah, s.res_first, s.res_min, s.res_last, s.temp_max, grade, note, s.dev,
                s.v_start, v_mid, None if s.early_drop is None else int(s.early_drop), int(s.res_est), ohi,
                s.stop_reason, s.avg_charge_ma, s.avg_discharge_ma, s.profile)
        if s.db_id is None:
            cur = self.con.execute(
                'INSERT INTO sessions (slot,start,end,task,chem,size,status,nominal,discharge_mah,charge_mah,'
                'res_first,res_min,res_last,temp_max,grade,note,dev,v_start,v_mid,early_drop,res_est,ohi,'
                'stop_reason,avg_charge_ma,avg_discharge_ma,profile) '
                'VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)', vals)
            s.db_id = cur.lastrowid
            if s.follows is not None and s.follows.db_id is not None:
                s.follows.follows = None      # no longer needed: keeps the chain of sessions short
            if planned is not None:
                self.con.execute('UPDATE sessions SET battery_id=? WHERE id=?', (planned, s.db_id))
        else:
            self.con.execute(
                'UPDATE sessions SET slot=?,start=?,end=?,task=?,chem=?,size=?,status=?,nominal=?,discharge_mah=?,'
                'charge_mah=?,res_first=?,res_min=?,res_last=?,temp_max=?,grade=?,note=?,dev=?,v_start=?,v_mid=?,'
                'early_drop=?,res_est=?,ohi=?,stop_reason=?,avg_charge_ma=?,avg_discharge_ma=?,profile=? WHERE id=?',
                vals + (s.db_id,))
        self.con.execute('DELETE FROM phases WHERE session_id=?', (s.db_id,))
        self.con.executemany('INSERT INTO phases VALUES (?,?,?,?,?,?,?,?)',
                             [(s.db_id, i, p.kind, p.start, p.end, p.mah, p.mv_start, p.mv_end)
                              for i, p in enumerate(s.phases)])
        s.dirty = False

    def save_dirty(self, tracker: Tracker):
        """Stores changed sessions. Sessions shorter than MIN_SECS are not stored: a running one waits,
        a closed one is dropped (and deleted if it was stored before)."""
        for s in tracker.closed:
            if s.end - s.start < MIN_SECS:
                if s.db_id is not None:
                    self.con.execute('DELETE FROM phases WHERE session_id=?', (s.db_id,))
                    self.con.execute('DELETE FROM sessions WHERE id=?', (s.db_id,))
                s.dirty = False
        for s in tracker.closed:              # first: a new session in the slot takes over their battery
            if s.dirty:
                self.save_session(s)
        for s in tracker.current.values():
            if s.dirty and s.end - s.start >= MIN_SECS:
                self.save_session(s)
        tracker.closed = [s for s in tracker.closed if s.dirty]   # keep only unsaved ones
        self.con.commit()

    def sessions(self, limit=500, deleted=False):
        """The latest sessions; deleted: include soft-deleted ones."""
        return self.con.execute(SESSION_SELECT + ('' if deleted else ' WHERE s.deleted IS NULL')
                                + ' ORDER BY s.start DESC LIMIT ?', (limit,)).fetchall()

    def battery_sessions(self, battery_id, deleted=False):
        return self.con.execute(SESSION_SELECT + ' WHERE s.battery_id=?' + ('' if deleted else ' AND s.deleted IS NULL')
                                + ' ORDER BY s.start DESC', (battery_id,)).fetchall()

    def delete_sessions(self, session_ids):
        """Soft delete: hidden from now on (also from the battery statistics); readings and phases stay."""
        self.con.executemany('UPDATE sessions SET deleted=? WHERE id=?', [(time.time(), i) for i in session_ids])
        self.con.commit()

    def undelete_sessions(self, session_ids):
        self.con.executemany('UPDATE sessions SET deleted=NULL WHERE id=?', [(i,) for i in session_ids])
        self.con.commit()

    def hard_delete_sessions(self, session_ids):
        """Remove sessions with their phases for good; the readings (samples) of the slot stay."""
        for i in session_ids:
            self.con.execute('DELETE FROM phases WHERE session_id=?', (i,))
            self.con.execute('DELETE FROM sessions WHERE id=?', (i,))
        self.con.commit()

    def phases(self, session_id):
        return self.con.execute('SELECT kind, start, end, mah FROM phases WHERE session_id=? ORDER BY idx',
                                (session_id,)).fetchall()

    # A battery chosen for a slot without a session ("planned"): the next session started there gets it.
    # Stored in the settings table as "<battery id> <time chosen>", so it outlasts a restart of the app.
    @staticmethod
    def _plan_key(dev, slot):
        return f'plan_{dev}_{slot}'

    def planned_battery(self, dev, slot):
        """(battery id, time it was chosen) planned for the next session in this slot, or None."""
        v = self.setting(self._plan_key(dev, slot))
        if not v:
            return None
        bid, t = v.split()
        return int(bid), float(t)

    def plan_battery(self, dev, slot, battery_id):
        """battery_id None: drop the plan."""
        if battery_id is None:
            self.con.execute('DELETE FROM settings WHERE key=?', (self._plan_key(dev, slot),))
            self.con.commit()
        else:
            self.set_setting(self._plan_key(dev, slot), f'{battery_id} {time.time():.0f}')

    def _take_plan(self, s: Session):
        """A new session: the battery planned for its slot, if it was chosen before the session started (a session
        rebuilt by resume() is older and keeps its own battery). The plan is used up; the battery's capacity
        becomes the nominal one."""
        plan = self.planned_battery(s.dev, s.slot)
        if not plan or s.start < plan[1] - 5:
            return None
        self.con.execute('DELETE FROM settings WHERE key=?', (self._plan_key(s.dev, s.slot),))   # saved with it
        b = self.battery(plan[0])
        if not b:
            return None
        if b['capacity']:
            s.nominal = b['capacity']
        return b['id']

    def set_session_meta(self, session_id, label=None, nominal=None, battery_id=False):
        if battery_id is not False:                       # None = no battery
            self.con.execute('UPDATE sessions SET battery_id=? WHERE id=?', (battery_id, session_id))
        if label is not None:
            self.con.execute('UPDATE sessions SET label=? WHERE id=?', (label, session_id))
        if nominal is not None:
            self.con.execute('UPDATE sessions SET nominal=? WHERE id=?', (nominal, session_id))
        self.con.commit()

    def _health_columns(self):
        """Version 11: health index (model.health). Sessions keep the voltage curve of their last discharge
        (v_start / v_mid in mV, early_drop) and whether the internal resistance was only estimated (res_est); the
        values are worked out from the stored readings by rate_missing() and all sessions are rated anew."""
        cols = [r[1] for r in self.con.execute('PRAGMA table_info(sessions)')]
        for col, typ in (('v_start', 'INTEGER'), ('v_mid', 'INTEGER'), ('early_drop', 'INTEGER'),
                         ('res_est', 'INTEGER DEFAULT 0')):
            if col not in cols:
                self.con.execute(f'ALTER TABLE sessions ADD COLUMN {col} {typ}')
        self.rate_missing()
        for (sid,) in self.con.execute('SELECT id FROM sessions').fetchall():
            self.rerate(sid, commit=False)

    def _ohi_column(self):
        """Version 12: the health index itself is stored (sessions.ohi) - tables show and sort by it."""
        if 'ohi' not in [r[1] for r in self.con.execute('PRAGMA table_info(sessions)')]:
            self.con.execute('ALTER TABLE sessions ADD COLUMN ohi INTEGER')
        for (sid,) in self.con.execute('SELECT id FROM sessions').fetchall():
            self.rerate(sid, commit=False)

    def _stop_reason_column(self):
        """Version 13: sessions.stop_reason = the error a charger stopped the task with (e.g. SkyRC capacity limit);
        such sessions were stored as 'removed' before: they are found in their readings and re-rated."""
        if 'stop_reason' not in [r[1] for r in self.con.execute('PRAGMA table_info(sessions)')]:
            self.con.execute("ALTER TABLE sessions ADD COLUMN stop_reason TEXT DEFAULT ''")
        for sid, dev, slot, start, end in self.con.execute(
                'SELECT id, dev, slot, start, end FROM sessions WHERE status=?', (REMOVED,)).fetchall():
            row = self.con.execute("SELECT mode_str FROM samples WHERE dev=? AND slot=? AND mode=20 AND mode_str "
                                   "NOT IN ('', 'error') AND t BETWEEN ? AND ? ORDER BY t DESC LIMIT 1",
                                   (dev, slot, start, end)).fetchone()
            if row:
                self.con.execute('UPDATE sessions SET status=?, stop_reason=? WHERE id=?', (ABORTED, row[0], sid))
                self.rerate(sid, commit=False)

    def _currents_profile_columns(self):
        """Version 15: sessions.avg_charge_ma / avg_discharge_ma (time-weighted average currents, model.CurrentAverage),
        worked out from the stored readings, and sessions.profile (the charger's program as JSON, see set_profile;
        unknown for older sessions)."""
        cols = [r[1] for r in self.con.execute('PRAGMA table_info(sessions)')]
        for col, typ in (('avg_charge_ma', 'INTEGER'), ('avg_discharge_ma', 'INTEGER'), ('profile', 'TEXT')):
            if col not in cols:
                self.con.execute(f'ALTER TABLE sessions ADD COLUMN {col} {typ}')
        for sid, dev, slot, start, end in self.con.execute(
                'SELECT id, dev, slot, start, end FROM sessions').fetchall():
            chg, dis = average_currents(self.con.execute(
                'SELECT t, ma FROM samples WHERE dev=? AND slot=? AND t BETWEEN ? AND ? ORDER BY t',
                (dev, slot, start, end)))
            self.con.execute('UPDATE sessions SET avg_charge_ma=?, avg_discharge_ma=? WHERE id=?', (chg, dis, sid))

    def set_profile(self, session_id, profile):
        """profile: dict - 'prog' = mc5000.Program as dict (complete or only what the charger reports), 'pid' = id
        of the saved profile it came from (or None), 'source' = 'battbench' (started by BattBench) or 'charger'
        (battery type, task and currents read from the charger, the rest unknown)."""
        self.con.execute('UPDATE sessions SET profile=? WHERE id=?',
                         (json.dumps(profile) if profile is not None else None, session_id))
        self.con.commit()

    def _skyrc_stops(self):
        """Version 14: MC5000 readings of a task the charger stopped (status 0 with an error, e.g. capacity limit)
        were stored as idle; they become errors (mode 20, the error text, no current) from their raw answer. A
        'removed' session followed by such an error becomes 'aborted' with the reason; 'contact lost' means the cell
        was taken out, so such sessions are 'removed'."""
        from .device_skyrc import MC5000_ERRORS
        fixed = []
        for dev, slot, t, raw in self.con.execute(
                "SELECT s.dev, s.slot, s.t, s.raw FROM samples s JOIN devices d ON d.id = s.dev "
                "WHERE d.model = 'MC5000' AND s.mode = 0 AND s.raw LIKE '0f%'").fetchall():
            try:
                p = bytes.fromhex(raw)
            except ValueError:
                continue
            if len(p) >= 22 and p[2] == 0x91 and p[18] == 0 and p[20] in MC5000_ERRORS:
                fixed.append((MC5000_ERRORS[p[20]], dev, slot, t))
        self.con.executemany('UPDATE samples SET mode=20, mode_str=?, ma=0, secs=0 WHERE dev=? AND slot=? AND t=?',
                             fixed)
        for sid, dev, slot, end in self.con.execute(
                'SELECT id, dev, slot, end FROM sessions WHERE status=?', (REMOVED,)).fetchall():
            row = self.con.execute("SELECT mode_str FROM samples WHERE dev=? AND slot=? AND mode=20 AND t > ? AND "
                                   "t <= ? ORDER BY t LIMIT 1", (dev, slot, end - 1, end + 600)).fetchone()
            if row and row[0] not in ('', 'error', CONTACT_LOST):
                self.con.execute('UPDATE sessions SET status=?, stop_reason=? WHERE id=?', (ABORTED, row[0], sid))
                self.rerate(sid, commit=False)
        for (sid,) in self.con.execute('SELECT id FROM sessions WHERE status=? AND stop_reason=?',
                                       (ABORTED, CONTACT_LOST)).fetchall():
            self.con.execute("UPDATE sessions SET status=?, stop_reason='' WHERE id=?", (REMOVED, sid))
            self.rerate(sid, commit=False)

    def rate_missing(self):
        """At start: finished sessions with a discharge but without its voltage curve (measured before the health
        index, or the app was closed meanwhile) get it from the stored readings and are rated anew; so do sessions
        with a rating from an older version. v_mid = 0: no curve to be had (too short, readings gone)."""
        todo = self.con.execute('SELECT id, dev, slot, start, end FROM sessions WHERE discharge_mah IS NOT NULL '
                                'AND v_mid IS NULL AND status != ?', (RUNNING,)).fetchall()
        for sid, dev, slot, start, end in todo:
            dis = [p for p in self.phases(sid) if p[0] == DISCHARGE and p[2] > p[1]]
            c = None
            if dis:
                _kind, a, b, _mah = dis[-1]
                c = discharge_curve(self.con.execute('SELECT t, mv, ma FROM samples WHERE dev=? AND slot=? '
                                                     'AND t BETWEEN ? AND ? ORDER BY t', (dev, slot, a, b)).fetchall())
            est = self.con.execute("SELECT 1 FROM samples WHERE dev=? AND slot=? AND t BETWEEN ? AND ? AND res > 0 "
                                   "AND raw LIKE 'e5%' LIMIT 1", (dev, slot, start, end)).fetchone()
            self.con.execute('UPDATE sessions SET v_start=?, v_mid=?, early_drop=?, res_est=? WHERE id=?',
                             (c['v_start'] if c else None, c['v_mid'] if c else 0,
                              int(c['early_drop']) if c else None, int(bool(est)), sid))
            self.rerate(sid, commit=False)
        old = self.con.execute(f"SELECT id FROM sessions WHERE grade IS NOT NULL AND grade != '–' AND grade NOT IN "
                               f"({','.join('?' * len(GRADES))})", GRADES).fetchall()
        for (sid,) in old:
            self.rerate(sid, commit=False)
        self.con.commit()
        return len(todo) + len(old)

    def _rerate_all(self):
        """Version 10: a poor internal resistance caps the rating at good, and a last phase of a single reading (probe
        pulse when a cell is taken out of an A4 Air) is dropped - it took the charge counter as a discharge capacity.
        (9 was an unreleased first version of this.)"""
        for sid, idx in self.con.execute(
                'SELECT p.session_id, p.idx FROM phases p JOIN sessions s ON s.id = p.session_id '
                'WHERE s.status != ? AND p.end <= p.start AND p.idx > 0 '
                'AND p.idx = (SELECT MAX(idx) FROM phases WHERE session_id = p.session_id)', (RUNNING,)).fetchall():
            self.con.execute('DELETE FROM phases WHERE session_id=? AND idx=?', (sid, idx))
        for (sid,) in self.con.execute('SELECT id FROM sessions').fetchall():
            self.rerate(sid, commit=False)

    def rerate(self, session_id, commit=True):
        """Recompute capacities and grade (e.g. after the nominal capacity was changed)."""
        cols = [r[1] for r in self.con.execute('PRAGMA table_info(sessions)')]
        curve = ',v_start,v_mid,early_drop,res_est' if 'v_mid' in cols else ''     # before version 11: not yet
        curve += ',stop_reason' if 'stop_reason' in cols else ''                      # from version 13
        row = self.con.execute('SELECT slot,start,end,task,chem,size,status,nominal,res_first,res_min,'
                               'res_last,temp_max' + curve + ' FROM sessions WHERE id=?', (session_id,)).fetchone()
        s = Session(slot=row[0], start=row[1], end=row[2], task=row[3], chem=row[4], size=row[5],
                    status=row[6], nominal=row[7], res_first=row[8], res_min=row[9], res_last=row[10],
                    temp_max=row[11], db_id=session_id)
        if curve:
            s.v_start, s.v_mid, s.early_drop, s.res_est = row[12], row[13], row[14], bool(row[15])
            s.stop_reason = (row[16] if len(row) > 16 else '') or ''
        s.phases = [Phase(kind=k, start=a, end=b, mah=m) for k, a, b, m in self.phases(session_id)]
        grade, note, ohi = s.rating()
        self.con.execute('UPDATE sessions SET grade=?, note=?, discharge_mah=?, charge_mah=? WHERE id=?',
                         (grade, note, s.discharge_mah, s.charge_mah, session_id))
        if 'ohi' in cols:                                 # from version 12
            self.con.execute('UPDATE sessions SET ohi=? WHERE id=?', (ohi, session_id))
        if commit:
            self.con.commit()

    def session_row(self, session_id):
        return self.con.execute(SESSION_SELECT + ' WHERE s.id=?', (session_id,)).fetchone()

    def session_dict(self, session_id):
        row = self.session_row(session_id)
        return dict(zip(SESSION_FIELDS, row)) if row else None

    def battery_of(self, session_id):
        row = self.con.execute('SELECT battery_id FROM sessions WHERE id=?', (session_id,)).fetchone()
        return row[0] if row else None

    # ------------------------------------------------------------- batteries
    def batteries(self, deleted=False):
        """All batteries with number of sessions, the latest measured discharge capacity / grade, the model
        (id, maker, name), the end of the last measurement (session with a discharge capacity) / last charge,
        the time it was deleted (None) and the health index of the last measurement. deleted: include soft-deleted batteries."""
        return self.con.execute(
            'SELECT b.id, b.name, b.maker, b.capacity, b.type, b.description, '
            ' (SELECT COUNT(*) FROM sessions s WHERE s.battery_id=b.id AND s.deleted IS NULL), '
            ' (SELECT s.discharge_mah FROM sessions s WHERE s.battery_id=b.id AND s.discharge_mah > 0 AND s.deleted IS NULL '
            '  ORDER BY s.start DESC LIMIT 1), '
            ' (SELECT s.grade FROM sessions s WHERE s.battery_id=b.id AND s.discharge_mah > 0 AND s.deleted IS NULL '
            '  ORDER BY s.start DESC LIMIT 1), '
            ' b.model_id, m.maker, m.name, '
            ' (SELECT MAX(s.end) FROM sessions s WHERE s.battery_id=b.id AND s.discharge_mah > 0 AND s.deleted IS NULL), '
            ' (SELECT MAX(s.end) FROM sessions s WHERE s.battery_id=b.id AND s.charge_mah > 0 AND s.deleted IS NULL), '
            ' b.deleted, '
            ' (SELECT s.ohi FROM sessions s WHERE s.battery_id=b.id AND s.discharge_mah > 0 AND s.deleted IS NULL '
            '  ORDER BY s.start DESC LIMIT 1) '
            'FROM batteries b LEFT JOIN models m ON m.id = b.model_id '
            + ('' if deleted else 'WHERE b.deleted IS NULL ') + 'ORDER BY b.id').fetchall()

    def battery(self, battery_id, deleted=False):
        """One battery as dict (with 'deleted': time or None); deleted ones only with deleted=True."""
        row = self.con.execute(f"SELECT {','.join(BATTERY_FIELDS)}, deleted FROM batteries WHERE id=?"
                               + ('' if deleted else ' AND deleted IS NULL'), (battery_id,)).fetchone()
        return dict(zip(BATTERY_FIELDS + ['deleted'], row)) if row else None

    def next_battery_id(self):
        return (self.con.execute('SELECT MAX(id) FROM batteries').fetchone()[0] or 0) + 1

    def save_battery(self, b: dict, old_id=None):
        """Insert or update (old_id = id before editing; the id itself may be changed)."""
        vals = tuple(b[k] for k in BATTERY_FIELDS)
        if old_id is None:
            self.con.execute(f"INSERT INTO batteries ({','.join(BATTERY_FIELDS)},created) "
                             f"VALUES ({','.join('?' * len(vals))},?)", vals + (time.time(),))
        else:
            self.con.execute(f"UPDATE batteries SET {','.join(k + '=?' for k in BATTERY_FIELDS)} WHERE id=?",
                             vals + (old_id,))
            if b['id'] != old_id:
                self.con.execute('UPDATE sessions SET battery_id=? WHERE battery_id=?', (b['id'], old_id))
        self.con.commit()

    def delete_batteries(self, battery_ids):
        """Soft delete: hidden from now on; the id stays taken and the sessions stay assigned."""
        self.con.executemany('UPDATE batteries SET deleted=? WHERE id=?', [(time.time(), b) for b in battery_ids])
        self.con.commit()

    def undelete_batteries(self, battery_ids):
        self.con.executemany('UPDATE batteries SET deleted=NULL WHERE id=?', [(b,) for b in battery_ids])
        self.con.commit()

    def hard_delete_batteries(self, battery_ids):
        """Remove for good: their sessions lose the assignment (the sessions and readings stay)."""
        for b in battery_ids:
            self.con.execute('UPDATE sessions SET battery_id=NULL WHERE battery_id=?', (b,))
            self.con.execute('DELETE FROM batteries WHERE id=?', (b,))
        self.con.commit()

    def purge_deleted(self):
        """Remove all soft-deleted sessions, batteries and models for good."""
        sids = [r[0] for r in self.con.execute('SELECT id FROM sessions WHERE deleted IS NOT NULL')]
        bids = [r[0] for r in self.con.execute('SELECT id FROM batteries WHERE deleted IS NOT NULL')]
        mids = [r[0] for r in self.con.execute('SELECT id FROM models WHERE deleted IS NOT NULL')]
        self.hard_delete_sessions(sids)
        self.hard_delete_batteries(bids)
        self.hard_delete_models(mids)

    def deleted_counts(self):
        """Soft-deleted (sessions, batteries, models)."""
        return tuple(self.con.execute(f'SELECT COUNT(*) FROM {t} WHERE deleted IS NOT NULL').fetchone()[0]
                     for t in ('sessions', 'batteries', 'models'))

    def size(self):
        """Bytes of the database file including its write-ahead log."""
        return sum(os.path.getsize(self.path + x) for x in ('', '-wal') if os.path.exists(self.path + x))

    def stats(self):
        """Number of entries: readings, sessions, phases, batteries, models, chargers (deleted ones included)."""
        n = {t: self.con.execute(f'SELECT COUNT(*) FROM {t}').fetchone()[0]
             for t in ('samples', 'sessions', 'phases', 'batteries', 'models', 'devices')}
        n['compressed'] = self.con.execute('SELECT COUNT(*) FROM samples WHERE raw=?', (COMPRESSED,)).fetchone()[0]
        n['compressed_sessions'] = self.con.execute(
            'SELECT COUNT(*) FROM sessions s WHERE EXISTS (SELECT 1 FROM samples x WHERE x.dev=s.dev AND x.slot=s.slot '
            'AND x.t BETWEEN s.start AND s.end AND x.raw=?)', (COMPRESSED,)).fetchone()[0]
        return n

    def optimize(self):
        """VACUUM (rewrite the file without free pages) and shrink the write-ahead log."""
        self.con.commit()
        self.con.execute('VACUUM')
        self.con.execute('PRAGMA wal_checkpoint(TRUNCATE)')

    def makers(self):
        return [r[0] for r in self.con.execute(
            "SELECT maker FROM models WHERE maker != '' AND deleted IS NULL UNION "
            "SELECT maker FROM batteries WHERE maker != '' AND deleted IS NULL "
            'ORDER BY 1 COLLATE NOCASE')]

    # ------------------------------------------------------------- devices
    def devices(self):
        return [dict(zip(DEVICE_FIELDS, r)) for r in self.con.execute(
            f"SELECT {','.join(DEVICE_FIELDS)} FROM devices ORDER BY id")]

    def device_for(self, key, model, label, slots, version):
        """Id of a connected charger (created on first contact). The first real N8 takes over the
        data recorded before chargers were told apart. A charger reachable over USB and Bluetooth (A4 Air) has
        a key for each; the worker finds out that two devices are the same one by comparing their readings and
        then joins them (merge), the second key goes to alt_key."""
        row = self.con.execute('SELECT id FROM devices WHERE key=? OR alt_key=?', (key, key)).fetchone()
        if row is None and model == 'NXHOSTP':
            row = self.con.execute('SELECT id FROM devices WHERE key=?', (LEGACY_N8,)).fetchone()
            if row:
                self.con.execute('UPDATE devices SET key=? WHERE id=?', (key, row[0]))
        if row:
            self.con.execute('UPDATE devices SET slots=?, version=?, last_seen=? WHERE id=?',
                             (slots, version, time.time(), row[0]))
            self.con.commit()
            return row[0]
        names = {r[0] for r in self.con.execute('SELECT name FROM devices')}
        name, n = label, 2
        while name in names:
            name, n = f'{label} {n}', n + 1
        dev = self.con.execute('INSERT INTO devices (key,model,name,slots,version,last_seen) VALUES (?,?,?,?,?,?)',
                               (key, model, name, slots, version, time.time())).lastrowid
        self.con.commit()
        return dev

    def merge_devices(self, src, dst):
        """src turned out to be the same charger as dst (same readings over the other connection): move its
        samples and sessions to dst (sessions overlapping one of dst on the same slot are duplicates and are
        dropped), keep its key as dst's alt_key and delete it."""
        key = self.con.execute('SELECT key FROM devices WHERE id=?', (src,)).fetchone()
        if key is None:
            return
        self.con.execute('UPDATE OR IGNORE samples SET dev=? WHERE dev=?', (dst, src))
        self.con.execute('DELETE FROM samples WHERE dev=?', (src,))
        self.con.execute('UPDATE OR IGNORE history SET dev=? WHERE dev=?', (dst, src))
        self.con.execute('DELETE FROM history WHERE dev=?', (src,))
        dup = [r[0] for r in self.con.execute(
            'SELECT a.id FROM sessions a JOIN sessions b ON b.dev=? AND b.slot=a.slot AND b.start<=a.end '
            'AND b.end>=a.start WHERE a.dev=?', (dst, src))]
        for sid in dup:
            self.con.execute('DELETE FROM phases WHERE session_id=?', (sid,))
            self.con.execute('DELETE FROM sessions WHERE id=?', (sid,))
        self.con.execute('UPDATE sessions SET dev=? WHERE dev=?', (dst, src))
        self.con.execute('UPDATE devices SET alt_key=COALESCE(alt_key, ?) WHERE id=?', (key[0], dst))
        self.con.execute('DELETE FROM devices WHERE id=?', (src,))
        self.con.commit()

    def set_device_name(self, dev, name):
        self.con.execute('UPDATE devices SET name=? WHERE id=?', (name, dev))
        self.con.commit()

    # ------------------------------------------------------------- models
    def models(self, deleted=False):
        """All models with the number of batteries of that model and the time it was deleted (None).
        deleted: include soft-deleted models."""
        return self.con.execute(
            f"SELECT {','.join('m.' + k for k in MODEL_FIELDS)}, "
            '(SELECT COUNT(*) FROM batteries b WHERE b.model_id=m.id AND b.deleted IS NULL), m.deleted '
            'FROM models m ' + ('' if deleted else 'WHERE m.deleted IS NULL ')
            + 'ORDER BY m.maker COLLATE NOCASE, m.name COLLATE NOCASE').fetchall()

    def model(self, model_id):
        row = self.con.execute(f"SELECT {','.join(MODEL_FIELDS)} FROM models WHERE id=?", (model_id,)).fetchone()
        return dict(zip(MODEL_FIELDS, row)) if row else None

    def find_model(self, maker, name):
        """(id, deleted) of the model with this maker and name, or (None, None)."""
        row = self.con.execute('SELECT id, deleted FROM models WHERE maker=? AND name=?', (maker, name)).fetchone()
        return (row[0], row[1]) if row else (None, None)

    def save_model(self, m: dict):
        """Insert (m['id'] None) or update. Batteries of the model take over name / maker / type / capacity.
        Returns the model id and the ids of its batteries (their sessions need a new rating)."""
        vals = (m['maker'], m['name'], m['type'], m['capacity'], m['note'])
        if m.get('id') is None:
            mid = self.con.execute('INSERT INTO models (maker,name,type,capacity,note) VALUES (?,?,?,?,?)',
                                   vals).lastrowid
        else:
            mid = m['id']
            self.con.execute('UPDATE models SET maker=?,name=?,type=?,capacity=?,note=?,deleted=NULL WHERE id=?',
                             vals + (mid,))                    # saving a deleted model brings it back
        self.con.execute('UPDATE batteries SET name=?, maker=?, type=?, capacity=? WHERE model_id=?',
                         (m['name'], m['maker'], m['type'], m['capacity'], mid))
        self.con.commit()
        return mid, [r[0] for r in self.con.execute('SELECT id FROM batteries WHERE model_id=?', (mid,))]

    def delete_models(self, model_ids):
        """Soft delete: hidden from now on; its batteries keep their values (maker / type / capacity)."""
        self.con.executemany('UPDATE models SET deleted=? WHERE id=?', [(time.time(), m) for m in model_ids])
        self.con.commit()

    def undelete_models(self, model_ids):
        self.con.executemany('UPDATE models SET deleted=NULL WHERE id=?', [(m,) for m in model_ids])
        self.con.commit()

    def hard_delete_models(self, model_ids):
        """Remove for good: its batteries lose the link but keep maker / type / capacity."""
        for m in model_ids:
            self.con.execute('UPDATE batteries SET model_id=NULL WHERE model_id=?', (m,))
            self.con.execute('DELETE FROM models WHERE id=?', (m,))
        self.con.commit()

    # ------------------------------------------------------------- resume
    def resume(self, tracker: Tracker, since=None):
        """Rebuild the open sessions (_open_starts: running, or finished with the cell still in the slot) and
        everything after `since` from the stored samples, so a restart of the app continues them instead of
        starting new ones. Sessions of the same slot that were cut off by a gap in the data during the 24 h before
        are rebuilt as well (they are joined again if the task kept running, see Tracker._continues).
        Label, nominal capacity and battery entered by the user are kept."""
        cands = ([since] if since is not None else []) + self._open_starts()
        if not cands:
            return
        t0 = self._rebuild_from(min(cands))
        old = self.con.execute('SELECT id, dev, slot, start, nominal, label, battery_id, deleted, profile '
                               'FROM sessions WHERE end >= ?', (t0 - GAP_SECS,)).fetchall()
        meta = {(r[1], r[2], round(r[3])): (r[4], r[5], r[6], r[7], r[8]) for r in old}
        for r in old:
            self.con.execute('DELETE FROM phases WHERE session_id=?', (r[0],))
            self.con.execute('DELETE FROM sessions WHERE id=?', (r[0],))
        cur = self.con.execute(f"SELECT {','.join(COLS)} FROM samples WHERE t >= ? ORDER BY t, dev, slot", (t0,))
        while True:
            rows = cur.fetchmany(5000)
            if not rows:
                break
            for r in rows:
                tracker.feed(Sample(*r))
        restored = []
        for s in tracker.sessions():
            m = meta.get((s.dev, s.slot, round(s.start)))
            if not m or m[2] is None:                 # joined session: take over a battery given to a part
                m = next((v for (dev, slot, st), v in meta.items()
                          if dev == s.dev and slot == s.slot and s.start <= st <= s.end and v[2] is not None), m)
            if m:
                s.nominal = m[0] or s.nominal
                s.profile = s.profile or m[4]
                restored.append((s, m[1], m[2], m[3]))
        self.save_dirty(tracker)
        for s, label, bid, deleted in restored:
            self.con.execute('UPDATE sessions SET label=?, battery_id=?, deleted=? WHERE id=?',
                             (label or '', bid, deleted, s.db_id))
        done = {r[0].db_id for r in restored}
        for s in tracker.sessions():          # new while the app was closed: the battery of the session before
            if s.db_id is not None and s.db_id not in done:
                bid = self._inherit(s)
                if bid is not None:
                    self.con.execute('UPDATE sessions SET battery_id=?, nominal=? WHERE id=?',
                                     (bid, s.nominal, s.db_id))
        self.con.commit()
