import functools
import os
import random
import re
import sqlite3
import time
import traceback

from flask import Flask, request, send_from_directory
from flask_socketio import SocketIO, emit, join_room, leave_room, disconnect

import protection
from protection import (
    AttemptTracker, RateLimiter,
    MAX_CONNECTIONS_PER_IP, MAX_NOTES_PER_BOARD, MAX_USERS_PER_ROOM,
)
from storage import BoardStore

app = Flask(__name__)

# Which websites may connect. While developing, anyone can. When deployed, set
# the ALLOWED_ORIGINS environment variable to your site, e.g.
#   ALLOWED_ORIGINS=https://my-whiteboard.netlify.app
# so other websites cannot use your server.
ALLOWED_ORIGINS = protection.parse_origins(os.environ.get('ALLOWED_ORIGINS'))

# max_http_buffer_size: the server refuses any single message bigger than this.
socketio = SocketIO(app, cors_allowed_origins=ALLOWED_ORIGINS,
                    max_http_buffer_size=protection.MAX_MESSAGE_BYTES)

# --- Serve the web page itself ---
# Open http://127.0.0.1:5000 and the whole app loads from here, so you
# don't need Live Server. Only these files are shared, nothing else in the
# folder (server.py, .venv, .git and so on stay private).
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
PUBLIC_FILES = {'index.html', 'app.js', 'call.js', 'safety.js', 'style.css',
                'socket.io.min.js', 'camtest.html'}


@app.route('/')
def serve_index():
    return send_from_directory(BASE_DIR, 'index.html')


@app.route('/<path:filename>')
def serve_public_file(filename):
    if filename in PUBLIC_FILES:
        return send_from_directory(BASE_DIR, filename)
    return 'Not found', 404

# --- Rooms ---
# Every board lives in its own "room". A room has its own notes and its own
# tombstones (the "this note was deleted" markers, see is_tombstoned).
# Socket.IO rooms make sure an update is only sent to people in that room.
boards = {}  # room_id -> {'notes': {...}, 'deleted': {...}, 'password': None or (salt, hash, iterations)}

# --- Saving boards ---
# `boards` above is the fast live copy. Every change is also written into a
# SQLite file, and a board is read back from it the first time someone opens it
# after a restart. Set the WHITEBOARD_DB environment variable to choose where
# the file lives (default: whiteboard.db next to this file).
DB_PATH = os.environ.get('WHITEBOARD_DB') or os.path.join(os.path.dirname(os.path.abspath(__file__)), 'whiteboard.db')
store = None


def init_store(path=None):
    """Open (or create) the database. Also used by the tests to simulate a restart."""
    global store
    store = BoardStore(path or DB_PATH)
    boards.clear()    # forget the live copies; they are re-read from the file when needed
    return store


init_store()
if store.path != ':memory:':
    print(f'[storage] using {store.path} ({store.count_notes()} notes saved)')

# --- Protection ---
limiter = RateLimiter()              # too many messages too fast -> dropped, then disconnected
attempts = AttemptTracker()          # too many wrong board passwords -> blocked for a while
ip_connections = {}                  # address -> how many connections it has open right now

# Behind a hosting proxy (Render, etc.) every visitor looks like the proxy's
# address. Set TRUST_PROXY=1 there, and we use the address the proxy saw.
TRUST_PROXY = os.environ.get('TRUST_PROXY') == '1'


def client_ip():
    if TRUST_PROXY:
        forwarded = request.headers.get('X-Forwarded-For', '')
        if forwarded:
            # The LAST entry is the one our own proxy wrote. Earlier ones can be faked by the visitor.
            return forwarded.split(',')[-1].strip()
    return request.remote_addr or 'unknown'


# How much each kind of message "costs" in the rate limiter. Cheap, frequent
# messages (cursor, move) cost 1; rare or heavy ones cost more.
def on_event(name, cost=1):
    """Like @socketio.on(name), plus: rate limit, and never crash on bad input."""
    def decorator(handler):
        @functools.wraps(handler)
        def wrapper(*args, **kwargs):
            verdict = limiter.check(request.sid, cost)
            if verdict != RateLimiter.OK:
                if verdict == RateLimiter.KICK:
                    emit('server_notice', {'message': 'You were sending too many messages, so the connection was closed.'})
                    disconnect()
                return {'status': 'rate_limited'}
            try:
                return handler(*args, **kwargs)
            except Exception:  # a strange message must never take the server down
                print(f'[error] while handling "{name}":')
                traceback.print_exc()
                return {'status': 'error'}
        return socketio.on(name)(wrapper)
    return decorator


# Colors for cursors. Inside one room each user gets a DIFFERENT color
# (first one nobody in the room is using), so "which color is who" in the
# top bar is never ambiguous.
COLORS = ['#e63946', '#2a9d8f', '#e9c46a', '#8338ec',
          '#fb5607', '#3a86ff', '#ff006e', '#06d6a0']
connected_users = {}  # socket_id -> {name, color, room, ip}


def pick_color(room, sid):
    used = {u['color'] for s, u in connected_users.items()
            if u['room'] == room and s != sid}
    free = [c for c in COLORS if c not in used]
    return free[0] if free else random.choice(COLORS)  # >8 users: reuse


def clean_name(raw):
    # Names come from the browser, so never trust them: trim, collapse
    # spaces, max 20 characters. (The client shows names as plain text,
    # never as HTML.)
    name = ' '.join(str(raw or '').split())[:20]
    return name or 'Guest'

# --- Voice/video calls ---
# The audio and video do NOT go through this server. Browsers send them
# directly to each other (WebRTC). This server only passes the small
# "hello, here's how to reach me" messages between them (called signaling),
# and keeps track of who is in each room's call.
MAX_CALL = 4  # everyone connects to everyone, so keep calls small
call_members = {}  # room -> set of socket ids currently in the call


def remove_from_call(sid, room):
    members = call_members.get(room)
    if members and sid in members:
        members.discard(sid)
        emit('call_peer_left', {'id': sid}, to=room)
        if not members:
            call_members.pop(room, None)


ROOM_PATTERN = re.compile(r'[^a-z0-9_-]')


def clean_room_id(raw):
    # Room ids come from the URL, so never trust them: lowercase letters,
    # digits, - and _ only, max 32 characters.
    room = ROOM_PATTERN.sub('', str(raw or '').lower())[:32]
    return room or 'main'


def get_board(room):
    if room not in boards:
        notes, deleted = store.load_room(room)    # empty for a brand-new board
        # No try/except on purpose: if the password cannot be read we must not
        # open the board to everyone. The error stops the join instead.
        password = store.load_password(room)
        boards[room] = {'notes': notes, 'deleted': deleted, 'password': password}
    return boards[room]


def users_in_room(room):
    return sum(1 for u in connected_users.values() if u['room'] == room)


def forget_board_if_empty(room):
    """Nobody is in this board any more: free its memory. The saved copy in
    the database stays, and it is loaded again when someone returns."""
    if room and users_in_room(room) == 0:
        boards.pop(room, None)


def current_room():
    user = connected_users.get(request.sid)
    return user['room'] if user else None


def is_tombstoned(board, note_id, incoming_time):
    # An edit that is NOT newer than the delete is stale -> ignore it
    deleted = board['deleted']
    return note_id in deleted and incoming_time <= deleted[note_id]


def broadcast_user_list(room):
    users = [
        {'id': sid, 'name': u['name'], 'color': u['color']}
        for sid, u in connected_users.items() if u['room'] == room
    ]
    emit('users_update', users, to=room)


@socketio.on('connect')
def handle_connect():
    sid = request.sid
    ip = client_ip()
    if ip_connections.get(ip, 0) >= MAX_CONNECTIONS_PER_IP:
        print(f'[protection] too many connections from {ip}, refused')
        return False                       # returning False refuses the connection
    ip_connections[ip] = ip_connections.get(ip, 0) + 1
    connected_users[sid] = {'name': 'Guest', 'color': COLORS[0], 'room': None, 'ip': ip}
    print('A user connected:', sid)
    # Name, color and board are sent later, when the user tells us WHICH
    # room they want and WHO they are ('join').


def password_problem_for_join(room, board, supplied):
    """Why this person may not enter a protected board, or None if they may."""
    key = f'{client_ip()}|{room}'
    if attempts.is_blocked(key):
        return 'too_many_attempts'
    if not supplied:
        return 'password_required'
    salt, digest, iterations = board['password']
    if not protection.verify_password(supplied, salt, digest, iterations):
        attempts.record_failure(key)
        return 'wrong_password'
    attempts.clear(key)
    return None


@on_event('join', cost=25)
def handle_join(data=None):
    sid = request.sid
    user = connected_users.get(sid)
    if not user:
        return

    data = data if isinstance(data, dict) else {}
    room = clean_room_id(data.get('room'))

    def deny(reason):
        emit('join_denied', {'room': room, 'reason': reason})
        forget_board_if_empty(room)

    try:
        board = get_board(room)
    except sqlite3.Error:
        return deny('unavailable')

    # Already inside this board? Then there is nothing to check again.
    if user['room'] != room:
        if users_in_room(room) >= MAX_USERS_PER_ROOM:
            return deny('room_full')
        if board['password']:
            reason = password_problem_for_join(room, board, data.get('password'))
            if reason:
                return deny(reason)

    # Switching rooms: leave the old one first
    old_room = user['room']
    if old_room and old_room != room:
        remove_from_call(sid, old_room)
        leave_room(old_room)
        user['room'] = None
        emit('user_disconnected', {'id': sid}, to=old_room)
        broadcast_user_list(old_room)
        forget_board_if_empty(old_room)

    join_room(room)
    user['name'] = clean_name(data.get('name'))
    user['color'] = pick_color(room, sid)
    user['room'] = room
    print(f'{user["name"]} ({sid}) joined room "{room}"')

    # Tell this user their own id, name and color
    emit('your_info', {'id': sid, 'name': user['name'], 'color': user['color']})
    emit('board_info', {'protected': bool(board['password'])})
    # Send the room's current board to the newly joined user
    emit('board_state', {'notes': board['notes'], 'deleted': board['deleted']})
    broadcast_user_list(room)


@on_event('set_password', cost=25)
def handle_set_password(data=None):
    """Protect the board with a password, change it, or (empty password) remove it.

    Anyone who is inside the board can do this: they already got in, either
    because the board was open or because they knew the password.
    """
    room = current_room()
    if not room:
        return {'status': 'error', 'message': 'Join a board first.'}
    board = get_board(room)
    raw = data.get('password') if isinstance(data, dict) else None

    if raw is None or raw == '':
        board['password'] = None
        store.remove_password(room)
    else:
        problem = protection.password_problem(raw)
        if problem:
            return {'status': 'error', 'message': problem}
        salt, digest = protection.hash_password(raw)
        board['password'] = (salt, digest, protection.PBKDF2_ITERATIONS)
        store.save_password(room, salt, digest, protection.PBKDF2_ITERATIONS)

    protected = bool(board['password'])
    emit('board_info', {'protected': protected}, to=room)
    return {'status': 'ok', 'protected': protected}


@on_event('set_name', cost=10)
def handle_set_name(data=None):
    # A user renamed themselves: update and tell the whole room
    user = connected_users.get(request.sid)
    if not user or not user['room']:
        return
    user['name'] = clean_name(data.get('name') if isinstance(data, dict) else None)
    emit('your_info', {'id': request.sid, 'name': user['name'], 'color': user['color']})
    broadcast_user_list(user['room'])


@on_event('note_created', cost=5)
def handle_note_created(data=None):
    room = current_room()
    if not room:
        return
    note = protection.clean_note(data)     # only known fields, safe values
    if note is None:
        return
    board = get_board(room)
    notes, note_id = board['notes'], note['id']

    if is_tombstoned(board, note_id, note['updatedAt']):
        return  # an old copy of a deleted note, ignore it
    if note_id not in notes and len(notes) >= MAX_NOTES_PER_BOARD:
        # Tell the sender, so their screen can drop the note too
        emit('server_notice', {
            'message': f'This board is full ({MAX_NOTES_PER_BOARD} notes max). Delete some notes first.',
            'noteId': note_id,
        })
        return

    if board['deleted'].pop(note_id, None) is not None:  # newer than the delete -> note is back (undo)
        store.remove_tombstone(room, note_id)
    notes[note_id] = note
    store.save_note(room, note)
    emit('note_created', note, to=room, include_self=False)


@on_event('note_moved', cost=1)
def handle_note_moved(data=None):
    room = current_room()
    if not room:
        return {'status': 'no_room'}
    move = protection.clean_move(data)
    if move is None:
        return {'status': 'bad_data'}
    board = get_board(room)
    notes, note_id = board['notes'], move['id']

    if is_tombstoned(board, note_id, move['updatedAt']):
        return {'status': 'deleted'}  # a late move for a note that was already deleted
    if note_id not in notes:
        return {'status': 'unknown_note'}

    # LWW rule: only apply this edit if it's newer than what we already have.
    # If an older/delayed message arrives after a newer one, we silently
    # drop it — this is what makes conflicting edits converge correctly.
    if move['updatedAt'] < notes[note_id].get('updatedAt', 0):
        return {'status': 'stale'}  # stale update, ignore it

    notes[note_id]['x'] = move['x']
    notes[note_id]['y'] = move['y']
    notes[note_id]['updatedAt'] = move['updatedAt']
    store.save_note(room, notes[note_id])

    emit('note_moved', move, to=room, include_self=False)
    return {'status': 'ok'}  # ack, used for latency measurement in load tests


@on_event('note_text_changed', cost=2)
def handle_note_text_changed(data=None):
    room = current_room()
    if not room:
        return
    change = protection.clean_text_change(data)
    if change is None:
        return
    board = get_board(room)
    notes, note_id = board['notes'], change['id']

    if is_tombstoned(board, note_id, change['updatedAt']) or note_id not in notes:
        return  # late edit for a note that was deleted (or never existed)
    if change['updatedAt'] < notes[note_id].get('updatedAt', 0):
        return  # stale edit, drop it (same LWW rule as note_moved)

    notes[note_id]['text'] = change['text']
    notes[note_id]['updatedAt'] = change['updatedAt']
    store.save_note(room, notes[note_id])
    emit('note_text_changed', change, to=room, include_self=False)


@on_event('note_deleted', cost=3)
def handle_note_deleted(data=None):
    room = current_room()
    if not room or not isinstance(data, dict) or not protection.valid_id(data.get('id')):
        return
    board = get_board(room)
    notes, deleted = board['notes'], board['deleted']
    note_id = data['id']

    # Only notes that exist (or were already deleted) get a tombstone, so
    # nobody can fill the database with markers for notes that never existed.
    if note_id not in notes and note_id not in deleted:
        return

    deleted_at = protection.clean_time(data.get('deletedAt'))

    # LWW again: if someone edited the note AFTER this delete happened
    # (e.g. while the deleter was offline), the newer edit wins.
    if note_id in notes and notes[note_id].get('updatedAt', 0) > deleted_at:
        return

    notes.pop(note_id, None)
    deleted[note_id] = max(deleted.get(note_id, 0), deleted_at)
    store.delete_note(room, note_id, deleted[note_id])
    emit('note_deleted', {'id': note_id, 'deletedAt': deleted_at}, to=room, include_self=False)


@on_event('clear_board', cost=25)
def handle_clear_board():
    room = current_room()
    if not room:
        return
    board = get_board(room)
    now = int(time.time() * 1000)
    cleared = {}
    for note_id, note in board['notes'].items():
        cleared[note_id] = max(now, note.get('updatedAt', 0))
    board['deleted'].update(cleared)
    board['notes'].clear()
    store.clear_room(room, cleared)
    # Everyone in THIS room (including the sender) sees the board clear.
    # Other rooms are not touched.
    emit('board_cleared', to=room)


@on_event('cursor_move', cost=1)
def handle_cursor_move(data=None):
    sid = request.sid
    user = connected_users.get(sid)
    if not user or not user['room'] or not isinstance(data, dict):
        return
    x, y = protection.finite_number(data.get('x')), protection.finite_number(data.get('y'))
    if x is None or y is None:
        return
    emit('cursor_move', {
        'id': sid,
        'x': x,
        'y': y,
        'color': user['color'],
        'name': user['name']
    }, to=user['room'], include_self=False)


@on_event('call_join', cost=10)
def handle_call_join():
    sid = request.sid
    user = connected_users.get(sid)
    if not user or not user['room']:
        return
    room = user['room']
    members = call_members.setdefault(room, set())

    if sid in members:
        return
    if len(members) >= MAX_CALL:
        emit('call_full', {'max': MAX_CALL})
        return

    # Tell the newcomer who is already in the call. The newcomer is the one
    # who starts the connection to each of them.
    existing = [
        {'id': m, 'name': connected_users[m]['name'], 'color': connected_users[m]['color']}
        for m in members if m in connected_users
    ]
    members.add(sid)
    print(f'{user["name"]} joined the CALL in room "{room}" ({len(members)} in call)')
    emit('call_peers', existing)


@on_event('call_signal', cost=2)
def handle_call_signal(data=None):
    # Pass a connection message (offer / answer / network candidate) from
    # one person in the call to ONE other person in the same call.
    sid = request.sid
    user = connected_users.get(sid)
    if not user or not user['room'] or not isinstance(data, dict):
        return
    members = call_members.get(user['room'], set())
    target = data.get('to')
    if sid not in members or target not in members:
        return

    if data.get('kind') != 'candidate':  # candidates are too noisy to print
        print(f'call: {data.get("kind")} from {user["name"]} -> {connected_users[target]["name"]}')
    payload = {k: data[k] for k in ('kind', 'sdp', 'candidate') if k in data}
    payload.update({'from': sid, 'name': user['name'], 'color': user['color']})
    emit('call_signal', payload, to=target)


@on_event('call_leave', cost=2)
def handle_call_leave():
    user = connected_users.get(request.sid)
    if user and user['room']:
        print(f'{user["name"]} left the CALL in room "{user["room"]}"')
        remove_from_call(request.sid, user['room'])


@socketio.on('disconnect')
def handle_disconnect():
    sid = request.sid
    print('A user disconnected:', sid)
    limiter.forget(sid)
    user = connected_users.pop(sid, None)
    if not user:
        return
    ip_connections[user['ip']] = max(0, ip_connections.get(user['ip'], 1) - 1)
    if ip_connections[user['ip']] == 0:
        ip_connections.pop(user['ip'], None)
    if user['room']:
        room = user['room']
        remove_from_call(sid, room)
        # Tell the room to remove this user's cursor and update the avatars
        emit('user_disconnected', {'id': sid}, to=room)
        broadcast_user_list(room)
        forget_board_if_empty(room)


if __name__ == '__main__':
    socketio.run(app, debug=True, port=5000)