"""SessionService: вхід, серверні сесії, CSRF і роль. Клієнт отримує лише випадкові токени."""
import base64
import hashlib
import hmac
import os
import secrets
from dataclasses import dataclass
from datetime import timedelta
from uuid import uuid4

from pydantic import Field

from competition_engine.contracts.errors import DomainError
from competition_engine.contracts.types import AccountRole, ReasonCode, SessionView
from .db import connect
from .zones import require_zone, utc_now

SESSION_COOKIE = 'competition_session'
CSRF_COOKIE = 'competition_csrf'
CSRF_HEADER = 'X-CSRF-Token'
SESSION_TTL = timedelta(hours=12)
_SCRYPT = dict(n=2 ** 14, r=8, p=1, dklen=32)


@dataclass(frozen=True)
class User:
    user_id: str
    login: str
    public_name: str
    role: AccountRole
    timezone: str
    session_id: str | None = None

    @property
    def is_organizer(self) -> bool:
        return self.role == AccountRole.ORGANIZER

    def view(self) -> SessionView:
        return SessionView(user_id=self.user_id, public_name=self.public_name, role=self.role, timezone=self.timezone)


class IssuedSession(SessionView):
    """SessionView для відповіді та токени для cookie. Токени не серіалізуються."""
    session_token: str = Field(exclude=True)
    csrf_token: str = Field(exclude=True)


def hash_password(password: str, salt: bytes | None = None) -> str:
    salt = salt if salt is not None else secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode('utf-8'), salt=salt, **_SCRYPT)
    enc = lambda b: base64.b64encode(b).decode('ascii')  # noqa: E731
    return f"scrypt${_SCRYPT['n']}${_SCRYPT['r']}${_SCRYPT['p']}${enc(salt)}${enc(digest)}"


def verify_password(password: str, encoded: str) -> bool:
    try:
        scheme, n, r, p, salt, digest = encoded.split('$')
        if scheme != 'scrypt':
            return False
        expected = base64.b64decode(digest)
        actual = hashlib.scrypt(password.encode('utf-8'), salt=base64.b64decode(salt),
                                n=int(n), r=int(r), p=int(p), dklen=len(expected))
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(actual, expected)


_DUMMY_HASH = hash_password('timing-equalizer', b'0' * 16)


class SessionService:
    def __init__(self, secret: bytes | None = None):
        raw = secret if secret is not None else os.getenv('SESSION_SECRET', '').encode('utf-8')
        if len(raw) < 16:
            raise RuntimeError('SESSION_SECRET має містити щонайменше 16 символів')
        self._secret = raw

    def _digest(self, token: str, purpose: bytes) -> bytes:
        return hmac.new(self._secret, purpose + b':' + token.encode('utf-8'), hashlib.sha256).digest()

    def authenticate(self, login: str, password: str) -> SessionView:
        with connect() as tx:
            row = tx.execute('''SELECT user_id, public_name, role, timezone, password_hash
                                FROM users WHERE login=%s''', (login,)).fetchone()
            if row is None:
                verify_password(password, _DUMMY_HASH)  # однаковий час для невідомого логіна
                raise DomainError(ReasonCode.UNAUTHENTICATED, 'Невірний логін або пароль.')
            user_id, public_name, role, zone, password_hash = row
            if not verify_password(password, password_hash):
                raise DomainError(ReasonCode.UNAUTHENTICATED, 'Невірний логін або пароль.')
            token, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
            tx.execute('DELETE FROM user_sessions WHERE user_id=%s AND expires_at <= now()', (user_id,))
            tx.execute('''INSERT INTO user_sessions (session_id, user_id, token_digest, csrf_digest, expires_at)
                          VALUES (%s,%s,%s,%s,%s)''',
                       (str(uuid4()), user_id, self._digest(token, b'session'), self._digest(csrf, b'csrf'),
                        utc_now() + SESSION_TTL))
        return IssuedSession(user_id=user_id, public_name=public_name, role=role, timezone=zone,
                             session_token=token, csrf_token=csrf)

    def resolve_user(self, session_token: str) -> User:
        if not session_token:
            raise DomainError(ReasonCode.UNAUTHENTICATED, 'Потрібен вхід.')
        with connect() as tx:
            row = tx.execute('''SELECT u.user_id, u.login, u.public_name, u.role, u.timezone, s.session_id
                                FROM user_sessions s JOIN users u USING (user_id)
                                WHERE s.token_digest=%s AND s.expires_at > now()''',
                             (self._digest(session_token, b'session'),)).fetchone()
        if row is None:
            raise DomainError(ReasonCode.UNAUTHENTICATED, 'Сесія недійсна або завершилась.')
        return User(row[0], row[1], row[2], AccountRole(row[3]), row[4], row[5])

    def verify_csrf(self, user: User, csrf_token: str | None) -> None:
        if not csrf_token:
            raise DomainError(ReasonCode.FORBIDDEN, 'Відсутній CSRF-токен.')
        with connect() as tx:
            row = tx.execute('SELECT csrf_digest FROM user_sessions WHERE session_id=%s', (user.session_id,)).fetchone()
        if row is None or not hmac.compare_digest(bytes(row[0]), self._digest(csrf_token, b'csrf')):
            raise DomainError(ReasonCode.FORBIDDEN, 'Недійсний CSRF-токен.')

    def revoke_session(self, session_id: str) -> None:
        with connect() as tx:
            tx.execute('DELETE FROM user_sessions WHERE session_id=%s', (session_id,))

    def update_timezone(self, user_id: str, timezone: str) -> SessionView:
        require_zone(timezone)
        with connect() as tx:
            row = tx.execute('''UPDATE users SET timezone=%s WHERE user_id=%s
                                RETURNING user_id, public_name, role, timezone''', (timezone, user_id)).fetchone()
        if row is None:
            raise DomainError(ReasonCode.NOT_FOUND, 'Користувача не знайдено.')
        return SessionView(user_id=row[0], public_name=row[1], role=row[2], timezone=row[3])
