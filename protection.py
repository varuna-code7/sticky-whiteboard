"""Protection for the server: limits, input checks and board passwords.

Everything here is plain Python with no Flask or Socket.IO inside, so each
piece is easy to test on its own. server.py uses these pieces.
"""
import hashlib
import hmac
import math
import os
import re
import secrets
import threading
import time


def _env_int(name, default):
    """Read a whole number from an environment variable, or use the default."""
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


# ------------------------------------------------------------------ limits
MAX_TEXT_LENGTH = 10_000          # characters in one note
MAX_NOTES_PER_BOARD = 300         # keeps the board fast for everyone
MAX_USERS_PER_ROOM = 30
MAX_ID_LENGTH = 80
COORD_LIMIT = 100_000             # notes and cursors must stay inside +-100000
MAX_MESSAGE_BYTES = 100_000       # biggest single message the server accepts
MAX_CONNECTIONS_PER_IP = _env_int('MAX_CONNECTIONS_PER_IP', 100)   # one college wifi may share an address
PASSWORD_MIN, PASSWORD_MAX = 4, 64
PBKDF2_ITERATIONS = 200_000       # how slow it is to guess a password (tests lower this)

NOTE_TYPES = ('sticky', 'paper', 'slide')
ID_PATTERN = re.compile(r'[A-Za-z0-9_-]{1,%d}' % MAX_ID_LENGTH)


# ------------------------------------------------------------------ rate limiting
class TokenBucket:
    """A bucket that holds 'tokens'. Each message takes some out and tokens
    drip back in over time. Empty bucket = too many messages, too fast."""

    def __init__(self, capacity, refill_per_second, now):
        self.capacity = capacity
        self.refill_per_second = refill_per_second
        self.tokens = capacity
        self.updated = now

    def take(self, cost, now):
        elapsed = max(0.0, now - self.updated)
        self.updated = now
        self.tokens = min(self.capacity, self.tokens + elapsed * self.refill_per_second)
        if self.tokens >= cost:
            self.tokens -= cost
            return True
        return False


class RateLimiter:
    """One bucket per connected user.

    check() answers OK, LIMITED (drop this message) or KICK (this user keeps
    flooding us, disconnect them).
    """
    OK, LIMITED, KICK = 'ok', 'limited', 'kick'

    def __init__(self, capacity=250, refill_per_second=100, max_strikes=50,
                 strike_window=10, clock=time.monotonic):
        self.capacity = capacity
        self.refill_per_second = refill_per_second
        self.max_strikes = max_strikes          # dropped messages ...
        self.strike_window = strike_window      # ... within this many seconds = kick
        self._clock = clock
        self._lock = threading.Lock()
        self._users = {}                        # key -> [bucket, [times of dropped messages]]

    def check(self, key, cost=1):
        with self._lock:
            now = self._clock()
            if key not in self._users:
                self._users[key] = [TokenBucket(self.capacity, self.refill_per_second, now), []]
            bucket, strikes = self._users[key]
            if bucket.take(cost, now):
                return self.OK
            strikes[:] = [t for t in strikes if now - t < self.strike_window]
            strikes.append(now)
            return self.KICK if len(strikes) >= self.max_strikes else self.LIMITED

    def forget(self, key):
        with self._lock:
            self._users.pop(key, None)


class AttemptTracker:
    """Counts wrong passwords. Too many in a short time = blocked for a while."""

    def __init__(self, max_attempts=5, window=300, clock=time.monotonic):
        self.max_attempts = max_attempts
        self.window = window                    # seconds
        self._clock = clock
        self._lock = threading.Lock()
        self._failures = {}                     # key -> [times of wrong passwords]

    def _recent(self, key, now):
        times = [t for t in self._failures.get(key, []) if now - t < self.window]
        if times:
            self._failures[key] = times
        else:
            self._failures.pop(key, None)
        return times

    def is_blocked(self, key):
        with self._lock:
            return len(self._recent(key, self._clock())) >= self.max_attempts

    def record_failure(self, key):
        with self._lock:
            now = self._clock()
            self._recent(key, now)
            self._failures.setdefault(key, []).append(now)

    def clear(self, key):
        with self._lock:
            self._failures.pop(key, None)


# ------------------------------------------------------------------ passwords
def password_problem(raw):
    """None if the password is acceptable, otherwise a message for the user."""
    if not isinstance(raw, str):
        return 'The password must be text.'
    if len(raw) < PASSWORD_MIN:
        return f'The password must be at least {PASSWORD_MIN} characters.'
    if len(raw) > PASSWORD_MAX:
        return f'The password can be at most {PASSWORD_MAX} characters.'
    return None


def hash_password(password, salt=None, iterations=None):
    """Turn a password into (salt, hash). The password itself is never stored.

    A random salt makes two boards with the same password get different
    hashes. PBKDF2 with many rounds makes each guess slow.
    """
    iterations = iterations or PBKDF2_ITERATIONS
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac('sha256', password.encode('utf-8'), salt, iterations)
    return salt, digest


def verify_password(password, salt, expected_digest, iterations):
    if not isinstance(password, str) or not password or len(password) > PASSWORD_MAX:
        return False
    _, digest = hash_password(password, salt, iterations)
    return hmac.compare_digest(digest, expected_digest)    # same time whether it matches or not


# ------------------------------------------------------------------ cleaning input
def valid_id(value):
    return isinstance(value, str) and ID_PATTERN.fullmatch(value) is not None


def finite_number(value):
    """The value if it is a real number (not text, not True/False, not NaN/infinity), else None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return value


def clean_coordinate(value, default=0):
    number = finite_number(value)
    if number is None:
        return default
    return max(-COORD_LIMIT, min(COORD_LIMIT, number))


def clean_text(value):
    return value[:MAX_TEXT_LENGTH] if isinstance(value, str) else ''


def clean_time(value, default=None):
    number = finite_number(value)
    if number is None or number < 0:
        return int(time.time() * 1000) if default is None else default
    return int(number)


def clean_note(data):
    """Rebuild a note from only the fields we know, with safe values.

    Unknown fields are thrown away, so nobody can fill the database with
    junk. Returns None if the note has no usable id.
    """
    if not isinstance(data, dict) or not valid_id(data.get('id')):
        return None
    color = data.get('colorIndex')
    return {
        'id': data['id'],
        'x': clean_coordinate(data.get('x')),
        'y': clean_coordinate(data.get('y')),
        'text': clean_text(data.get('text')),
        'updatedAt': clean_time(data.get('updatedAt')),
        'rotation': max(-10, min(10, finite_number(data.get('rotation')) or 0)),
        'colorIndex': color if isinstance(color, int) and not isinstance(color, bool) and 0 <= color <= 3 else 0,
        'noteType': data.get('noteType') if data.get('noteType') in NOTE_TYPES else 'sticky',
    }


def clean_move(data):
    if not isinstance(data, dict) or not valid_id(data.get('id')):
        return None
    return {'id': data['id'], 'x': clean_coordinate(data.get('x')),
            'y': clean_coordinate(data.get('y')), 'updatedAt': clean_time(data.get('updatedAt'))}


def clean_text_change(data):
    if not isinstance(data, dict) or not valid_id(data.get('id')):
        return None
    return {'id': data['id'], 'text': clean_text(data.get('text')), 'updatedAt': clean_time(data.get('updatedAt'))}


def parse_origins(raw):
    """Which websites may talk to the server. '*' (anyone) while developing."""
    if not raw or raw.strip() == '*':
        return '*'
    origins = [part.strip() for part in raw.split(',') if part.strip()]
    return origins or '*'