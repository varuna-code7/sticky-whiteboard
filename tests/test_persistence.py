"""Boards must survive a server restart."""
import sqlite3
import time

import pytest

import server
from storage import BoardStore, TOMBSTONE_MAX_AGE_MS
from tests.conftest import board_of, note, restart_server
from tests.helpers import drain, only


# Real-looking times. (Tiny fake numbers like 2000 would count as "years old",
# and the startup cleanup of old delete markers would remove them.)
NOW = int(time.time() * 1000)


def new_joiner(room='room1'):
    client = server.socketio.test_client(server.app)
    client.emit('join', {'room': room, 'name': 'After restart'})
    return only(drain(client), 'board_state')[0]


# ---------------------------------------------------------------- surviving a restart

def test_notes_survive_a_restart(make_client, db_file):
    a = make_client('room1', 'A')
    a.emit('note_created', note('n1', updated_at=1000, text='first', noteType='paper'))

    restart_server(db_file)

    state = new_joiner()
    assert state['notes']['n1']['text'] == 'first'
    assert state['notes']['n1']['noteType'] == 'paper'


def test_moves_and_edits_are_saved_too(make_client, db_file):
    a = make_client('room1', 'A')
    a.emit('note_created', note('n1', updated_at=1000))
    a.emit('note_moved', {'id': 'n1', 'x': 77, 'y': 88, 'updatedAt': 2000})
    a.emit('note_text_changed', {'id': 'n1', 'text': 'edited', 'updatedAt': 3000})

    restart_server(db_file)

    saved = new_joiner()['notes']['n1']
    assert (saved['x'], saved['y'], saved['text'], saved['updatedAt']) == (77, 88, 'edited', 3000)


def test_a_move_on_its_own_is_saved(make_client, db_file):
    a = make_client('room1', 'A')
    a.emit('note_created', note('n1', updated_at=1000))
    a.emit('note_moved', {'id': 'n1', 'x': 321, 'y': 654, 'updatedAt': 2000})    # nothing else after this

    restart_server(db_file)

    saved = new_joiner()['notes']['n1']
    assert (saved['x'], saved['y']) == (321, 654)


def test_a_deleted_note_stays_deleted_after_a_restart(make_client, db_file):
    a = make_client('room1', 'A')
    a.emit('note_created', note('n1', updated_at=NOW))
    a.emit('note_deleted', {'id': 'n1', 'deletedAt': NOW + 1000})

    restart_server(db_file)

    state = new_joiner()
    assert state['notes'] == {}
    assert state['deleted'] == {'n1': NOW + 1000}


def test_the_tombstone_still_blocks_old_copies_after_a_restart(make_client, db_file):
    a = make_client('room1', 'A')
    a.emit('note_created', note('n1', updated_at=NOW))
    a.emit('note_deleted', {'id': 'n1', 'deletedAt': NOW + 1000})
    restart_server(db_file)

    late = make_client('room1', 'Late')
    late.emit('note_created', note('n1', updated_at=NOW))       # an old copy from an offline device

    assert 'n1' not in board_of()['notes']


def test_undo_after_delete_removes_the_saved_tombstone(make_client, db_file):
    a = make_client('room1', 'A')
    a.emit('note_created', note('n1', updated_at=NOW))
    a.emit('note_deleted', {'id': 'n1', 'deletedAt': NOW + 1000})
    a.emit('note_created', note('n1', updated_at=NOW + 2000, text='back'))      # undo

    restart_server(db_file)

    state = new_joiner()
    assert state['notes']['n1']['text'] == 'back'
    assert state['deleted'] == {}


def test_delete_all_is_saved(make_client, db_file):
    a = make_client('room1', 'A')
    a.emit('note_created', note('n1', updated_at=1000))
    a.emit('note_created', note('n2', updated_at=1000))
    a.emit('clear_board')

    restart_server(db_file)

    state = new_joiner()
    assert state['notes'] == {}
    assert set(state['deleted']) == {'n1', 'n2'}


def test_boards_stay_separate_after_a_restart(make_client, db_file):
    a = make_client('alpha', 'A')
    b = make_client('beta', 'B')
    a.emit('note_created', note('n1', updated_at=1000, text='in alpha'))
    b.emit('note_created', note('n2', updated_at=1000, text='in beta'))

    restart_server(db_file)

    assert list(new_joiner('alpha')['notes']) == ['n1']
    assert list(new_joiner('beta')['notes']) == ['n2']
    assert new_joiner('gamma')['notes'] == {}


def test_last_writer_wins_still_works_with_saved_data(make_client, db_file):
    a = make_client('room1', 'A')
    a.emit('note_created', note('n1', updated_at=5000, text='newest'))
    restart_server(db_file)

    late = make_client('room1', 'Late')
    late.emit('note_text_changed', {'id': 'n1', 'text': 'stale', 'updatedAt': 4000})

    assert board_of()['notes']['n1']['text'] == 'newest'


def test_a_restart_with_no_changes_keeps_everything_identical(make_client, db_file):
    a = make_client('room1', 'A')
    a.emit('note_created', note('n1', updated_at=1000))
    before = board_of()['notes']['n1']

    restart_server(db_file)

    assert new_joiner()['notes']['n1'] == before


# ---------------------------------------------------------------- safety

def test_a_broken_database_never_stops_live_sync(make_client):
    a = make_client('room1', 'A')
    b = make_client('room1', 'B')
    drain(a), drain(b)
    server.store._db.close()                       # the disk "fails"

    a.emit('note_created', note('n1'))
    a.emit('note_moved', {'id': 'n1', 'x': 5, 'y': 5, 'updatedAt': 2000})

    messages = drain(b)
    assert only(messages, 'note_created')[0]['id'] == 'n1'     # users still see each other
    assert only(messages, 'note_moved')[0]['x'] == 5


def test_strange_note_ids_are_refused_before_they_reach_the_database(make_client, db_file):
    a = make_client('room1', 'A')
    a.emit('note_created', note("x'; DROP TABLE notes; --", updated_at=NOW))
    a.emit('note_created', note('safe', updated_at=NOW))

    restart_server(db_file)

    assert list(new_joiner()['notes']) == ['safe']


def test_the_database_itself_is_safe_from_injection(tmp_path):
    """Even if a strange value did reach the database layer, it is only ever data, never SQL."""
    path = str(tmp_path / 'inject.db')
    store = BoardStore(path)
    nasty = "x'; DROP TABLE notes; --"
    store.save_note("room'; DROP TABLE notes; --", note(nasty, updated_at=NOW))
    store.delete_note('room', nasty, NOW)

    tables = {r[0] for r in sqlite3.connect(path).execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {'notes', 'tombstones', 'board_security'} <= tables
    assert nasty in store.load_room("room'; DROP TABLE notes; --")[0]


def test_emoji_quotes_and_long_text_are_saved_exactly(make_client, db_file):
    text = 'Hello 👋 "quotes" \'single\' <b>tags</b> \n new line — தமிழ் ' + 'x' * 5000
    a = make_client('room1', 'A')
    a.emit('note_created', note('n1', updated_at=1000, text=text))

    restart_server(db_file)

    assert new_joiner()['notes']['n1']['text'] == text


# ---------------------------------------------------------------- the store itself

def test_store_saves_updates_and_loads_notes(tmp_path):
    store = BoardStore(str(tmp_path / 's.db'))
    store.save_note('r', note('n1', updated_at=1, text='one'))
    store.save_note('r', note('n1', updated_at=2, text='two'))        # same note again = update, not a copy
    store.save_note('other', note('n9'))

    notes, deleted = store.load_room('r')
    assert list(notes) == ['n1'] and notes['n1']['text'] == 'two'
    assert deleted == {}
    assert store.count_notes() == 2


def test_store_remembers_deletes(tmp_path):
    store = BoardStore(str(tmp_path / 's.db'))
    store.save_note('r', note('n1'))
    store.delete_note('r', 'n1', 500)

    assert store.load_room('r') == ({}, {'n1': 500})
    store.remove_tombstone('r', 'n1')
    assert store.load_room('r') == ({}, {})


def test_old_tombstones_are_cleaned_up_but_recent_ones_stay(tmp_path):
    path = str(tmp_path / 's.db')
    store = BoardStore(path)
    now = 10 * TOMBSTONE_MAX_AGE_MS
    store.save_tombstone('r', 'ancient', now - TOMBSTONE_MAX_AGE_MS - 1)
    store.save_tombstone('r', 'recent', now - 1000)

    store.purge_old_tombstones(now_ms=now)

    assert store.load_room('r')[1] == {'recent': now - 1000}


def test_a_damaged_row_is_skipped_not_fatal(tmp_path):
    store = BoardStore(str(tmp_path / 's.db'))
    store.save_note('r', note('good'))
    store._db.execute("INSERT INTO notes (room, id, data, updated_at) VALUES ('r', 'bad', 'not json {{', 1)")
    store._db.commit()

    notes, _ = store.load_room('r')
    assert list(notes) == ['good']


def test_the_database_file_is_created_on_disk(tmp_path):
    path = tmp_path / 'new.db'
    BoardStore(str(path)).save_note('r', note('n1'))
    assert path.exists() and path.stat().st_size > 0


def test_very_old_delete_markers_are_dropped_at_startup(make_client, db_file):
    ancient = NOW - TOMBSTONE_MAX_AGE_MS - 5000
    a = make_client('room1', 'A')
    a.emit('note_created', note('n1', updated_at=ancient - 1000))
    a.emit('note_deleted', {'id': 'n1', 'deletedAt': ancient})

    restart_server(db_file)

    assert new_joiner()['deleted'] == {}