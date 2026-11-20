import json
import uuid
from typing import Optional

import flask
from flask import current_app, session
from flask_login import logout_user
from time import time

from app import config
from app.log import LOG

try:
    import cPickle as pickle
except ImportError:
    import pickle

import itsdangerous
from flask.sessions import SessionMixin, SessionInterface
from werkzeug.datastructures import CallbackDict

SESSION_PREFIX = "session"

# Probes must not depend on Redis nor create a session on every call
SESSIONLESS_PATH_PREFIX = "/health"

SUDO_TIME_KEY = "sudo_time"
# Id of the user the sudo mode was granted to. Sudo mode is only valid for that
# user, so a session cannot be used to approve a sensitive action performed as
# another principal.
SUDO_USER_ID_KEY = "sudo_user_id"

# How long sudo mode lasts once entered. Shared by @sudo_required and the
# Proton link gate so they cannot drift apart.
SUDO_MODE_SECONDS_VALID = 120


class ServerSession(CallbackDict, SessionMixin):
    def __init__(self, initial=None, session_id=None):
        def on_update(self):
            self.modified = True

        super(ServerSession, self).__init__(initial, on_update)
        self.session_id = session_id
        self.modified = False


class RedisSessionStore(SessionInterface):
    def __init__(self, redis_w, redis_r, app):
        self._redis_w = redis_w
        self._redis_r = redis_r
        self._app = app

    @classmethod
    def _get_signer(cls, app) -> itsdangerous.Signer:
        return itsdangerous.Signer(
            app.secret_key, salt="session", key_derivation="hmac"
        )

    @classmethod
    def _get_key(cls, session_Id: str) -> str:
        return f"{SESSION_PREFIX}:{session_Id}"

    @classmethod
    def extract_and_validate_session_id(
        cls, app: flask.Flask, request: flask.Request
    ) -> Optional[str]:
        unverified_session_Id = request.cookies.get(app.config["SESSION_COOKIE_NAME"])
        if not unverified_session_Id:
            return None
        signer = cls._get_signer(app)
        try:
            sid_as_bytes = signer.unsign(unverified_session_Id)
            return sid_as_bytes.decode()
        except itsdangerous.BadSignature:
            return None

    def purge_session(self, session: ServerSession):
        # Drop every value, otherwise leftovers like the sudo mode state would
        # be carried over to the session created for the next request
        session.clear()
        try:
            self._redis_w.delete(self._get_key(session.session_id))
            session.session_id = str(uuid.uuid4())
        except AttributeError:
            pass

    def _should_unpickle(self) -> bool:
        return config.SESSION_PICKLE_FALLBACK

    def _serialize(self, session: ServerSession) -> bytes:
        if config.SESSION_JSON_SERIALIZATION:
            return json.dumps(dict(session)).encode()
        return pickle.dumps(dict(session))

    def _deserialize(self, val: bytes) -> Optional[dict]:
        try:
            data = json.loads(val)
            return data if isinstance(data, dict) else None
        except Exception:
            pass

        # Only try pickle if we still support the fallback
        if not self._should_unpickle():
            return None

        try:
            data = pickle.loads(val)
        except Exception:
            LOG.w("Cannot deserialize session value")
            return None
        return data if isinstance(data, dict) else None

    def open_session(self, app: flask.Flask, request: flask.Request):
        session_id = self.extract_and_validate_session_id(app, request)
        if not session_id:
            return ServerSession(session_id=str(uuid.uuid4()))

        val = self._redis_r.get(self._get_key(session_id))
        if val is not None:
            data = self._deserialize(val)
            if data is not None:
                return ServerSession(data, session_id=session_id)
        return ServerSession(session_id=str(uuid.uuid4()))

    def save_session(
        self, app: flask.Flask, session: ServerSession, response: flask.Response
    ):
        if flask.has_request_context() and flask.request.path.startswith(
            SESSIONLESS_PATH_PREFIX
        ):
            return
        domain = self.get_cookie_domain(app)
        path = self.get_cookie_path(app)
        httponly = self.get_cookie_httponly(app)
        secure = self.get_cookie_secure(app)
        expires = self.get_expiration_time(app, session)
        samesite = self.get_cookie_samesite(app)
        val = self._serialize(session)
        ttl = int(app.permanent_session_lifetime.total_seconds())
        # Only 5 minutes for non-authenticated sessions.
        # We need to keep the non-authenticated ones because the csrf token is stored in the session.
        if "_user_id" not in session:
            ttl = 300
        self._redis_w.setex(
            name=self._get_key(session.session_id),
            value=val,
            time=ttl,
        )
        # Werkzeug >= 2.3 only accepts str cookie values
        signed_session_id = (
            self._get_signer(app)
            .sign(itsdangerous.want_bytes(session.session_id))
            .decode()
        )
        response.set_cookie(
            self.get_cookie_name(app),
            signed_session_id,
            expires=expires,
            httponly=httponly,
            domain=domain,
            path=path,
            secure=secure,
            samesite=samesite,
        )


def rotate_session():
    """Drop the current session and start a fresh one with a new session id.

    Call it right before logging a user in to prevent session fixation.
    """
    purge_fn = getattr(current_app.session_interface, "purge_session", None)
    if callable(purge_fn):
        purge_fn(session)
    else:
        session.clear()


def logout_session():
    logout_user()
    rotate_session()


def set_session_sudo_mode(user_id: int):
    """Grant sudo mode to the session, bound to the user it was granted for"""
    session[SUDO_TIME_KEY] = int(time())
    session[SUDO_USER_ID_KEY] = user_id


def clear_session_sudo_mode():
    session.pop(SUDO_TIME_KEY, None)
    session.pop(SUDO_USER_ID_KEY, None)


def is_session_sudo_mode_active(user_id: int, max_age_seconds: int) -> bool:
    """Whether the session holds a fresh sudo mode granted to user_id.

    The user id has to match: a session cannot approve a sensitive action
    performed as another user.
    """
    sudo_time = session.get(SUDO_TIME_KEY)
    if sudo_time is None:
        return False
    if session.get(SUDO_USER_ID_KEY) != user_id:
        return False
    return (time() - int(sudo_time)) <= max_age_seconds
