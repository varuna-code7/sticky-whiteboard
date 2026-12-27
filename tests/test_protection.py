"""Protection: rate limits, input checks, size limits and board passwords."""
import math
import sqlite3
import time

import pytest

import protection
import server
from protection import (
    AttemptTracker, RateLimiter, TokenBucket,
    clean_move, clean_note, clean_text_change, hash_password, parse_origins,
    password_problem, valid_id, verify_password,
)
from tests.conftest import board_of, note, restart_server
from tests.helpers import drain, only

NOW = int(time.time() * 1000)


class FakeClock:
    """A clock we can move by hand, so time-based rules are tested without waiting."""
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


# =============================================================== rate limiting (units)

def test_bucket_allows_a_burst_then_blocks_then_refills():
    bucket = TokenBucket(capacity=10, refill_per_second=5, now=0)
    assert all(bucket.take(1, now=0) for _ in range(10))
    assert bucket.take(1, now=0) is False
    assert bucket.take(1, now=1) is True            # one second later, 5 tokens came back


def test_bucket_never_holds_more_than_its_capacity():
    bucket = TokenBucket(capacity=10, refill_per_second=5, now=0)
    assert bucket.take(10, now=1000) is True        # a long wait does not store up extra tokens
    assert bucket.take(1, now=1000) is False


def test_limiter_gives_every_user_their_own_bucket():
    limiter = RateLimiter(capacity=3, refill_per_second=0, clock=FakeClock())
    assert [limiter.check('a') for _ in range(3)] == ['ok'] * 3
    assert limiter.check('a') == 'limited'
    assert limiter.check('b') == 'ok'


def test_expensive_messages_cost_more():
    limiter = RateLimiter(capacity=10, refill_per_second=0, clock=FakeClock())
    assert limiter.check('a', cost=8) == 'ok'
    assert limiter.check('a', cost=8) == 'limited'
    assert limiter.check('a', cost=2) == 'ok'


def test_limiter_kicks_a_user_who_keeps_flooding():
    limiter = RateLimiter(capacity=1, refill_per_second=0, max_strikes=3, clock=FakeClock())
    limiter.check('a')
    assert [limiter.check('a') for _ in range(3)] == ['limited', 'limited', 'kick']


def test_old_strikes_are_forgotten():
    clock = FakeClock()
    limiter = RateLimiter(capacity=1, refill_per_second=0, max_strikes=3, strike_window=10, clock=clock)
    limiter.check('a'), limiter.check('a'), limiter.check('a')      # two strikes
    clock.advance(11)
    assert limiter.check('a') == 'limited'                          # counting starts again


def test_a_forgotten_user_starts_with_a_full_bucket():
    limiter = RateLimiter(capacity=1, refill_per_second=0, clock=FakeClock())
    limiter.check('a')
    assert limiter.check('a') == 'limited'
    limiter.forget('a')
    assert limiter.check('a') == 'ok'


# =============================================================== wrong-password tracking (units)

def test_too_many_wrong_passwords_block_for_a_while():
    clock = FakeClock()
    tracker = AttemptTracker(max_attempts=3, window=300, clock=clock)
    for _ in range(3):
        assert not tracker.is_blocked('ip')
        tracker.record_failure('ip')
    assert tracker.is_blocked('ip')
    assert not tracker.is_blocked('someone-else')
    clock.advance(301)
    assert not tracker.is_blocked('ip')


def test_clearing_resets_the_count():
    tracker = AttemptTracker(max_attempts=2, clock=FakeClock())
    tracker.record_failure('ip'), tracker.record_failure('ip')
    tracker.clear('ip')
    assert not tracker.is_blocked('ip')


# =============================================================== passwords (units)

def test_a_password_is_checked_without_being_stored():
    salt, digest = hash_password('correct horse')
    assert b'correct horse' not in digest and b'correct horse' not in salt
    assert verify_password('correct horse', salt, digest, protection.PBKDF2_ITERATIONS)
    assert not verify_password('correct horsE', salt, digest, protection.PBKDF2_ITERATIONS)
    assert not verify_password('', salt, digest, protection.PBKDF2_ITERATIONS)
    assert not verify_password(None, salt, digest, protection.PBKDF2_ITERATIONS)
    assert not verify_password('x' * 500, salt, digest, protection.PBKDF2_ITERATIONS)


def test_the_same_password_gets_a_different_hash_each_time():
    (salt1, hash1), (salt2, hash2) = hash_password('same-password'), hash_password('same-password')
    assert salt1 != salt2 and hash1 != hash2


@pytest.mark.parametrize('bad', [None, 1234, ['abcd'], 'abc', 'x' * 65, ''])
def test_unacceptable_passwords_are_explained(bad):
    assert isinstance(password_problem(bad), str)


@pytest.mark.parametrize('good', ['abcd', 'a longer pass phrase', 'x' * 64, 'தமிழ்-பாஸ்-1'])
def test_acceptable_passwords(good):
    assert password_problem(good) is None


# =============================================================== cleaning input (units)

def test_a_clean_note_keeps_only_the_known_fields():
    cleaned = clean_note({**note('n1', updated_at=5), 'evil': 'x' * 1000, 'script': '<script>'})
    assert set(cleaned) == {'id', 'x', 'y', 'text', 'updatedAt', 'rotation', 'colorIndex', 'noteType'}


@pytest.mark.parametrize('bad_id', [None, '', 'a b', 'a' * 81, 'x\n', 5, "x'; DROP TABLE notes", '<script>', '../etc', ['a']])
def test_bad_note_ids_are_refused(bad_id):
    assert not valid_id(bad_id)
    assert clean_note(note(bad_id)) is None
    assert clean_move({'id': bad_id, 'x': 1, 'y': 1}) is None
    assert clean_text_change({'id': bad_id, 'text': 'hi'}) is None


def test_real_note_ids_are_accepted():
    assert valid_id('note-1764318000000-k3j9x2a')
    assert valid_id('loadtest-note-3')


@pytest.mark.parametrize('junk', [None, 5, 'text', [], True])
def test_things_that_are_not_notes_are_refused(junk):
    assert clean_note(junk) is None and clean_move(junk) is None and clean_text_change(junk) is None


@pytest.mark.parametrize('value, expected', [
    (50, 50), (-3.5, -3.5), (10 ** 9, protection.COORD_LIMIT), (-10 ** 9, -protection.COORD_LIMIT),
    (math.nan, 0), (math.inf, 0), (-math.inf, 0), ('5', 0), (None, 0), (True, 0), ([1], 0),
])
def test_coordinates_are_kept_inside_safe_limits(value, expected):
    assert clean_note(note('n1', x=value))['x'] == expected


def test_long_text_is_cut_and_non_text_becomes_empty(monkeypatch):
    monkeypatch.setattr(protection, 'MAX_TEXT_LENGTH', 20)
    assert clean_note(note('n1', text='x' * 100))['text'] == 'x' * 20
    assert clean_note(note('n1', text=12345))['text'] == ''
    assert clean_note(note('n1', text=None))['text'] == ''


def test_choices_fall_back_to_safe_defaults():
    cleaned = clean_note(note('n1', noteType='<b>evil</b>', colorIndex=99, rotation=9999))
    assert (cleaned['noteType'], cleaned['colorIndex'], cleaned['rotation']) == ('sticky', 0, 10)
    assert clean_note(note('n1', colorIndex=True))['colorIndex'] == 0
    assert clean_note(note('n1', colorIndex=2, noteType='slide'))['colorIndex'] == 2
    assert clean_note(note('n1', noteType='slide'))['noteType'] == 'slide'


def test_times_are_whole_numbers_and_bad_times_become_now():
    assert clean_note(note('n1', updated_at=1234.9))['updatedAt'] == 1234
    for bad in (None, 'yesterday', -5, math.nan):
        assert abs(clean_note(note('n1', updated_at=bad))['updatedAt'] - time.time() * 1000) < 5000


def test_allowed_websites_setting():
    assert parse_origins(None) == '*' and parse_origins('') == '*' and parse_origins(' * ') == '*'
    assert parse_origins('https://a.com, https://b.com ,') == ['https://a.com', 'https://b.com']


def test_server_uses_the_message_size_limit():
    assert server.socketio.server.eio.max_http_buffer_size == protection.MAX_MESSAGE_BYTES


# =============================================================== rate limiting (server)

def test_normal_use_is_never_limited(make_client):
    a, b = make_client('r', 'A'), make_client('r', 'B')
    a.emit('note_created', note('n1', updated_at=NOW))
    drain(b)
    for i in range(100):                                    # a long, fast drag
        a.emit('note_moved', {'id': 'n1', 'x': i, 'y': i, 'updatedAt': NOW + i})
    assert len(only(drain(b), 'note_moved')) == 100


def test_messages_over_the_limit_are_dropped(make_client):
    a, b = make_client('r', 'A'), make_client('r', 'B')
    a.emit('note_created', note('n1', updated_at=NOW))
    server.limiter = RateLimiter(capacity=5, refill_per_second=0, max_strikes=1000)
    drain(b)

    acks = [a.emit('note_moved', {'id': 'n1', 'x': i, 'y': 0, 'updatedAt': NOW + i}, callback=True) for i in range(8)]

    assert [ack['status'] for ack in acks] == ['ok'] * 5 + ['rate_limited'] * 3
    assert len(only(drain(b), 'note_moved')) == 5


def test_a_flooding_user_is_disconnected_and_others_are_fine(make_client):
    spammer, victim = make_client('r', 'Spammer'), make_client('r', 'Victim')
    drain(victim)

    for i in range(2000):
        if not spammer.is_connected():
            break
        spammer.emit('cursor_move', {'x': i, 'y': i})

    assert not spammer.is_connected()
    assert victim.is_connected()
    victim.emit('cursor_move', {'x': 1, 'y': 1})                # the server is still healthy


def test_one_users_flood_does_not_use_up_someone_elses_allowance(make_client):
    spammer, other = make_client('r', 'Spammer'), make_client('r', 'Other')
    server.limiter = RateLimiter(capacity=5, refill_per_second=0, max_strikes=1000)
    for _ in range(20):
        spammer.emit('cursor_move', {'x': 1, 'y': 1})
    drain(other)
    other.emit('note_created', note('n1', updated_at=NOW))
    assert 'n1' in board_of('r')['notes']


# =============================================================== input checks (server)

def test_unknown_fields_are_not_stored_or_forwarded(make_client):
    a, b = make_client('r', 'A'), make_client('r', 'B')
    drain(b)
    a.emit('note_created', {**note('n1', updated_at=NOW), 'evil': 'x' * 5000, 'x': 10 ** 12})

    received = only(drain(b), 'note_created')[0]
    assert 'evil' not in received and received['x'] == protection.COORD_LIMIT
    assert 'evil' not in board_of('r')['notes']['n1']


def test_long_text_is_cut_before_saving_and_sharing(make_client, monkeypatch):
    monkeypatch.setattr(protection, 'MAX_TEXT_LENGTH', 30)
    a, b = make_client('r', 'A'), make_client('r', 'B')
    a.emit('note_created', note('n1', updated_at=NOW))
    drain(b)

    a.emit('note_text_changed', {'id': 'n1', 'text': 'y' * 500, 'updatedAt': NOW + 1})

    assert board_of('r')['notes']['n1']['text'] == 'y' * 30
    assert only(drain(b), 'note_text_changed')[0]['text'] == 'y' * 30


def test_notes_with_bad_ids_are_ignored(make_client):
    a, b = make_client('r', 'A'), make_client('r', 'B')
    drain(b)
    for bad in ("x'; DROP TABLE notes; --", '<img src=x>', '', 'a' * 200):
        a.emit('note_created', note(bad, updated_at=NOW))
    assert board_of('r')['notes'] == {}
    assert only(drain(b), 'note_created') == []


@pytest.mark.parametrize('event', ['note_created', 'note_moved', 'note_text_changed', 'note_deleted',
                                   'cursor_move', 'set_name', 'set_password', 'call_signal'])
def test_strange_messages_never_break_the_server(make_client, event):
    a, b = make_client('r', 'A'), make_client('r', 'B')
    server.limiter = RateLimiter(capacity=10 ** 6, refill_per_second=10 ** 6)     # this test is about bad data, not speed
    for junk in (None, 5, 'text', [], [1, 2], {}, {'id': {'nested': 1}}, {'id': None, 'x': 'a'}, {'text': 1}):
        a.emit(event, junk)
    a.emit(event)                                            # no data at all
    drain(b)

    a.emit('note_created', note('n1', updated_at=NOW))       # and normal use still works
    assert only(drain(b), 'note_created')[0]['id'] == 'n1'


def test_a_message_with_no_data_is_ignored_quietly(make_client, capsys):
    a = make_client('r', 'A')
    server.limiter = RateLimiter(capacity=10 ** 6, refill_per_second=10 ** 6)
    capsys.readouterr()

    for event in ('note_created', 'note_moved', 'note_text_changed', 'note_deleted',
                  'cursor_move', 'set_name', 'set_password', 'call_signal', 'join'):
        a.emit(event)

    output = capsys.readouterr()
    assert 'Traceback' not in output.out + output.err        # handled calmly, no scary error in the log


def test_moves_and_edits_for_unknown_notes_are_ignored(make_client):
    a, b = make_client('r', 'A'), make_client('r', 'B')
    drain(b)
    ack = a.emit('note_moved', {'id': 'ghost', 'x': 1, 'y': 1, 'updatedAt': NOW}, callback=True)
    a.emit('note_text_changed', {'id': 'ghost', 'text': 'boo', 'updatedAt': NOW})

    assert ack == {'status': 'unknown_note'}
    assert board_of('r')['notes'] == {}
    assert drain(b) == []


def test_deleting_a_note_that_never_existed_leaves_no_marker(make_client):
    a = make_client('r', 'A')
    for i in range(50):
        a.emit('note_deleted', {'id': f'never-{i}', 'deletedAt': NOW})
    assert board_of('r')['deleted'] == {}


def test_cursor_positions_must_be_real_numbers(make_client):
    a, b = make_client('r', 'A'), make_client('r', 'B')
    drain(b)
    for bad in ({'x': 'a', 'y': 1}, {'x': None, 'y': 1}, {'x': math.nan, 'y': 1}, {'x': True, 'y': 1}, {'x': 1}):
        a.emit('cursor_move', bad)
    assert only(drain(b), 'cursor_move') == []
    a.emit('cursor_move', {'x': 1.5, 'y': -2})
    assert only(drain(b), 'cursor_move')[0]['x'] == 1.5


# =============================================================== size limits (server)

def test_a_full_board_refuses_new_notes_and_tells_the_sender(make_client, monkeypatch):
    monkeypatch.setattr(server, 'MAX_NOTES_PER_BOARD', 3)
    a, b = make_client('r', 'A'), make_client('r', 'B')
    for i in range(3):
        a.emit('note_created', note(f'n{i}', updated_at=NOW))
    drain(a), drain(b)

    a.emit('note_created', note('n-extra', updated_at=NOW))

    notice = only(drain(a), 'server_notice')[0]
    assert notice['noteId'] == 'n-extra' and 'full' in notice['message']
    assert 'n-extra' not in board_of('r')['notes']
    assert only(drain(b), 'note_created') == []


def test_a_full_board_still_allows_changes_to_existing_notes(make_client, monkeypatch):
    monkeypatch.setattr(server, 'MAX_NOTES_PER_BOARD', 2)
    a = make_client('r', 'A')
    a.emit('note_created', note('n1', updated_at=NOW))
    a.emit('note_created', note('n2', updated_at=NOW))

    a.emit('note_created', note('n1', updated_at=NOW + 5, text='updated copy'))     # same id, not a new note
    a.emit('note_deleted', {'id': 'n2', 'deletedAt': NOW + 6})
    a.emit('note_created', note('n3', updated_at=NOW + 7))                        # room again after the delete

    assert set(board_of('r')['notes']) == {'n1', 'n3'}
    assert board_of('r')['notes']['n1']['text'] == 'updated copy'


def test_a_full_room_refuses_more_people(make_client, monkeypatch):
    monkeypatch.setattr(server, 'MAX_USERS_PER_ROOM', 2)
    make_client('r', 'A'), make_client('r', 'B')

    late = make_client('r', 'C', join=False)
    late.emit('join', {'room': 'r', 'name': 'C'})
    messages = drain(late)

    assert only(messages, 'join_denied') == [{'room': 'r', 'reason': 'room_full'}]
    assert only(messages, 'board_state') == []
    assert server.users_in_room('r') == 2


def test_a_room_with_space_accepts_people_again_after_someone_leaves(make_client, monkeypatch):
    monkeypatch.setattr(server, 'MAX_USERS_PER_ROOM', 2)
    a, _ = make_client('r', 'A'), make_client('r', 'B')
    a.disconnect()
    assert make_client('r', 'C').info is not None


def test_one_address_cannot_open_unlimited_connections(monkeypatch):
    monkeypatch.setattr(server, 'MAX_CONNECTIONS_PER_IP', 2)
    first = server.socketio.test_client(server.app)
    second = server.socketio.test_client(server.app)
    third = server.socketio.test_client(server.app)

    assert first.is_connected() and second.is_connected()
    assert not third.is_connected()

    first.disconnect()
    assert server.socketio.test_client(server.app).is_connected()      # a slot is free again


def test_the_forwarded_address_is_only_trusted_when_told_to(monkeypatch):
    with server.app.test_request_context('/', headers={'X-Forwarded-For': 'fake, 9.9.9.9'}, environ_base={'REMOTE_ADDR': '1.2.3.4'}):
        assert server.client_ip() == '1.2.3.4'                          # ignored by default (it can be faked)
        monkeypatch.setattr(server, 'TRUST_PROXY', True)
        assert server.client_ip() == '9.9.9.9'                          # the address OUR proxy added, last in the list


# =============================================================== board passwords (server)

def set_password(client, password):
    return client.emit('set_password', {'password': password}, callback=True)


def visit(room, password=None):
    """A new person opens the board link. Returns (client, everything the server sent them)."""
    client = server.socketio.test_client(server.app)
    payload = {'room': room, 'name': 'Visitor'}
    if password is not None:
        payload['password'] = password
    client.emit('join', payload)
    return client, drain(client)


def test_an_open_board_says_it_is_not_protected(make_client):
    a = make_client('r', 'A')
    _, messages = visit('r')
    assert only(messages, 'board_info') == [{'protected': False}]


def test_protecting_a_board_tells_everyone_inside(make_client):
    a, b = make_client('r', 'A'), make_client('r', 'B')
    drain(b)

    assert set_password(a, 'secret-pass') == {'status': 'ok', 'protected': True}

    assert only(drain(b), 'board_info') == [{'protected': True}]
    assert board_of('r')['password'] is not None


def test_visitors_need_the_password_to_get_in(make_client):
    a = make_client('r', 'A')
    a.emit('note_created', note('n1', updated_at=NOW, text='private'))
    set_password(a, 'secret-pass')

    for attempt, reason in ((None, 'password_required'), ('', 'password_required'), ('wrong-pass', 'wrong_password')):
        client, messages = visit('r', attempt)
        assert only(messages, 'join_denied') == [{'room': 'r', 'reason': reason}]
        assert only(messages, 'board_state') == [] and only(messages, 'your_info') == []   # sees nothing at all
        assert server.users_in_room('r') == 1


def test_the_right_password_lets_you_in(make_client):
    a = make_client('r', 'A')
    a.emit('note_created', note('n1', updated_at=NOW, text='private'))
    set_password(a, 'secret-pass')

    _, messages = visit('r', 'secret-pass')

    assert only(messages, 'join_denied') == []
    assert only(messages, 'board_info') == [{'protected': True}]
    assert only(messages, 'board_state')[0]['notes']['n1']['text'] == 'private'


def test_a_visitor_cannot_use_the_board_without_getting_in(make_client):
    a = make_client('r', 'A')
    set_password(a, 'secret-pass')
    drain(a)

    outsider, _ = visit('r', 'wrong-pass')
    outsider.emit('note_created', note('sneaky', updated_at=NOW))
    outsider.emit('clear_board')
    outsider.emit('cursor_move', {'x': 1, 'y': 1})

    assert 'sneaky' not in board_of('r')['notes']
    assert drain(a) == []


def test_people_already_inside_are_not_thrown_out(make_client):
    a, b = make_client('r', 'A'), make_client('r', 'B')
    set_password(a, 'secret-pass')
    drain(a), drain(b)

    a.emit('note_created', note('n1', updated_at=NOW))
    assert only(drain(b), 'note_created')[0]['id'] == 'n1'


def test_repeated_wrong_guesses_lock_the_door_for_a_while(make_client):
    a = make_client('r', 'A')
    set_password(a, 'secret-pass')
    clock = FakeClock()
    server.attempts = AttemptTracker(clock=clock)

    for _ in range(5):
        visit('r', 'guess')
    _, messages = visit('r', 'secret-pass')                       # even the RIGHT password now
    assert only(messages, 'join_denied') == [{'room': 'r', 'reason': 'too_many_attempts'}]

    clock.advance(301)
    _, messages = visit('r', 'secret-pass')
    assert only(messages, 'board_state')


def test_a_correct_password_resets_the_wrong_guess_count(make_client):
    a = make_client('r', 'A')
    set_password(a, 'secret-pass')
    server.attempts = AttemptTracker(clock=FakeClock())

    for _ in range(4):
        visit('r', 'guess')
    assert only(visit('r', 'secret-pass')[1], 'board_state')           # in, with the 5th try
    for _ in range(4):
        visit('r', 'guess')
    assert only(visit('r', 'secret-pass')[1], 'board_state')           # not locked out: the count was reset


@pytest.mark.parametrize('bad', ['abc', 'x' * 65, 12345, ['abcd']])
def test_unacceptable_passwords_are_refused_and_the_board_stays_open(make_client, bad):
    a = make_client('r', 'A')
    reply = set_password(a, bad)
    assert reply['status'] == 'error' and reply['message']
    assert board_of('r')['password'] is None


def test_changing_the_password_replaces_the_old_one(make_client):
    a = make_client('r', 'A')
    set_password(a, 'old-password')
    set_password(a, 'new-password')

    assert only(visit('r', 'old-password')[1], 'join_denied')[0]['reason'] == 'wrong_password'
    assert only(visit('r', 'new-password')[1], 'board_state')


def test_an_empty_password_removes_the_protection(make_client):
    a = make_client('r', 'A')
    set_password(a, 'secret-pass')
    assert set_password(a, '') == {'status': 'ok', 'protected': False}
    assert only(visit('r')[1], 'board_state')


def test_you_must_be_inside_a_board_to_set_its_password(make_client):
    lonely = make_client(join=False)
    assert set_password(lonely, 'secret-pass')['status'] == 'error'


def test_the_password_survives_a_restart_and_is_still_required(make_client, db_file):
    a = make_client('r', 'A')
    a.emit('note_created', note('n1', updated_at=NOW))
    set_password(a, 'secret-pass')

    restart_server(db_file)

    assert only(visit('r')[1], 'join_denied')[0]['reason'] == 'password_required'
    assert only(visit('r', 'secret-pass')[1], 'board_state')[0]['notes']['n1']


def test_removing_the_password_also_survives_a_restart(make_client, db_file):
    a = make_client('r', 'A')
    set_password(a, 'secret-pass')
    set_password(a, '')

    restart_server(db_file)

    assert only(visit('r')[1], 'board_state') is not None
    assert only(visit('r')[1], 'join_denied') == []


def test_the_password_itself_is_never_written_to_disk(make_client, db_file):
    a = make_client('r', 'A')
    set_password(a, 'my-very-secret-phrase')
    server.store.close()
    server.init_store(db_file)

    raw = b''.join(open(path, 'rb').read() for path in (db_file, db_file + '-wal') if __import__('os').path.exists(path))
    assert b'my-very-secret-phrase' not in raw
    salt, digest, iterations = server.store.load_password('r')
    assert len(salt) == 16 and len(digest) == 32 and iterations == protection.PBKDF2_ITERATIONS


def test_if_the_database_cannot_be_read_a_board_is_not_opened_to_everyone(make_client):
    server.store._db.close()                                   # the disk "fails"
    _, messages = visit('never-seen-before')
    assert only(messages, 'join_denied') == [{'room': 'never-seen-before', 'reason': 'unavailable'}]
    assert only(messages, 'board_state') == []


# =============================================================== memory use

def test_a_board_is_forgotten_when_everyone_leaves_and_comes_back_from_disk(make_client):
    a = make_client('r', 'A')
    a.emit('note_created', note('n1', updated_at=NOW, text='still here'))
    a.disconnect()

    assert 'r' not in server.boards
    assert make_client('r', 'B').info is not None
    assert board_of('r')['notes']['n1']['text'] == 'still here'


def test_boards_are_forgotten_when_you_switch_away_too(make_client):
    a = make_client('r1', 'A')
    a.emit('join', {'room': 'r2', 'name': 'A'})
    assert 'r1' not in server.boards and 'r2' in server.boards


def test_refused_visitors_do_not_leave_boards_in_memory(make_client):
    a = make_client('r', 'A')
    set_password(a, 'secret-pass')
    a.disconnect()
    assert 'r' not in server.boards

    visit('r', 'wrong-pass')

    assert 'r' not in server.boards