"""Saves boards in a SQLite database file, so they survive a server restart.

SQLite is built into Python, so there is nothing extra to install.

Two things are saved for every board (room):
  * notes       - the notes that exist right now
  * tombstones  - small "this note was deleted at time T" markers (see server.py)

The server keeps its own live copy in memory for speed. This module only
writes every change down and reads the board back when it is first needed.
"""
import json
import sqlite3
import threading
import time

# Delete markers older than this are removed when the server starts. A device
# that stayed offline for longer than this could bring an old deleted note back.
TOMBSTONE_MAX_AGE_MS = 30 * 24 * 60 * 60 * 1000  # 30 days

SCHEMA = """
CREATE TABLE IF NOT EXISTS notes (
    room        TEXT    NOT NULL,
    id          TEXT    NOT NULL,
    data        TEXT    NOT NULL,      -- the whole note, as JSON
    updated_at  INTEGER NOT NULL,
    PRIMARY KEY (room, id)
);
CREATE TABLE IF NOT EXISTS board_security (
    room        TEXT    PRIMARY KEY,
    salt        BLOB    NOT NULL,      -- random, different for every board
    hash        BLOB    NOT NULL,      -- the scrambled password (the password itself is never saved)
    iterations  INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS tombstones (
    room        TEXT    NOT NULL,
    id          TEXT    NOT NULL,
    deleted_at  INTEGER NOT NULL,
    PRIMARY KEY (room, id)
);
"""


class BoardStore:
    def __init__(self, path=':memory:'):
        self.path = path
        # The server handles several users at once on different threads, so
        # one connection is shared and every operation takes this lock.
        self._lock = threading.RLock()
        self._db = sqlite3.connect(path, check_same_thread=False)
        if path != ':memory:':
            # WAL = faster writes, and readers don't block the writer
            self._db.execute('PRAGMA journal_mode=WAL')
        self._db.execute('PRAGMA synchronous=NORMAL')
        self._db.executescript(SCHEMA)
        self._db.commit()
        self.purge_old_tombstones()

    # ------------------------------------------------------------------ helpers

    def _write(self, sql, params=()):
        """Run one change. If the disk fails, say so but never crash the live board."""
        try:
            with self._lock, self._db:       # "with self._db" saves (commits) at the end
                self._db.execute(sql, params)
            return True
        except sqlite3.Error as err:
            print(f'[storage] could not save: {err}')
            return False

    # ------------------------------------------------------------------ reading

    def load_room(self, room):
        """Returns (notes, deleted) for one board: {id: note}, {id: deleted_at}."""
        try:
            with self._lock:
                note_rows = self._db.execute(
                    'SELECT id, data FROM notes WHERE room = ?', (room,)).fetchall()
                tomb_rows = self._db.execute(
                    'SELECT id, deleted_at FROM tombstones WHERE room = ?', (room,)).fetchall()
        except sqlite3.Error as err:
            print(f'[storage] could not load board "{room}": {err}')
            return {}, {}

        notes = {}
        for note_id, data in note_rows:
            try:
                notes[note_id] = json.loads(data)
            except ValueError:
                print(f'[storage] skipped a damaged note "{note_id}" in board "{room}"')
        return notes, {note_id: deleted_at for note_id, deleted_at in tomb_rows}

    def load_password(self, room):
        """(salt, hash, iterations) if the board has a password, else None.

        Unlike the other reads this does NOT hide errors: if the database
        cannot be read we must not pretend the board is open to everyone.
        """
        with self._lock:
            row = self._db.execute(
                'SELECT salt, hash, iterations FROM board_security WHERE room = ?', (room,)).fetchone()
        return (bytes(row[0]), bytes(row[1]), row[2]) if row else None

    def count_notes(self):
        with self._lock:
            return self._db.execute('SELECT COUNT(*) FROM notes').fetchone()[0]

    # ------------------------------------------------------------------ writing
    # Every value goes in through "?" placeholders, never pasted into the SQL
    # text, so a strange note id or board name can't change the query.

    def save_note(self, room, note):
        """Add the note, or replace it if it already exists."""
        return self._write(
            'INSERT INTO notes (room, id, data, updated_at) VALUES (?, ?, ?, ?) '
            'ON CONFLICT(room, id) DO UPDATE SET data = excluded.data, updated_at = excluded.updated_at',
            (room, note['id'], json.dumps(note), int(note.get('updatedAt', 0))))

    def delete_note(self, room, note_id, deleted_at):
        """Remove the note and leave a tombstone behind."""
        ok = self._write('DELETE FROM notes WHERE room = ? AND id = ?', (room, note_id))
        return self.save_tombstone(room, note_id, deleted_at) and ok

    def save_tombstone(self, room, note_id, deleted_at):
        return self._write(
            'INSERT INTO tombstones (room, id, deleted_at) VALUES (?, ?, ?) '
            'ON CONFLICT(room, id) DO UPDATE SET deleted_at = excluded.deleted_at',
            (room, note_id, int(deleted_at)))

    def remove_tombstone(self, room, note_id):
        """The note is back (undo), so it is no longer marked as deleted."""
        return self._write('DELETE FROM tombstones WHERE room = ? AND id = ?', (room, note_id))

    def clear_room(self, room, deleted):
        """Delete All: remove every note of the board, keep tombstones for them."""
        ok = self._write('DELETE FROM notes WHERE room = ?', (room,))
        for note_id, deleted_at in deleted.items():
            ok = self.save_tombstone(room, note_id, deleted_at) and ok
        return ok

    def save_password(self, room, salt, digest, iterations):
        return self._write(
            'INSERT INTO board_security (room, salt, hash, iterations) VALUES (?, ?, ?, ?) '
            'ON CONFLICT(room) DO UPDATE SET salt = excluded.salt, hash = excluded.hash, iterations = excluded.iterations',
            (room, salt, digest, int(iterations)))

    def remove_password(self, room):
        return self._write('DELETE FROM board_security WHERE room = ?', (room,))

    def purge_old_tombstones(self, now_ms=None):
        now_ms = int(time.time() * 1000) if now_ms is None else now_ms
        return self._write('DELETE FROM tombstones WHERE deleted_at < ?', (now_ms - TOMBSTONE_MAX_AGE_MS,))

    def close(self):
        with self._lock:
            self._db.close()