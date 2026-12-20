"""Shared state, for running more than one replica (#118).

REDIS_URL unset: one process, and everything below stays in its memory, as before. Set (redis://:password@host:6379/0):
chat conversations, the terminals' keystrokes, the sign-ins list, Claude's answers and which build Jobs have been
deployed are shared through Redis, so any replica can serve any request. API caches stay per replica.

Everything kept here expires: Redis holds no record that matters once it's gone (the audit trail is stdout and Events)."""
import hashlib
import json
import os
import secrets
import threading

URL = os.environ.get("REDIS_URL") or ""
P = "sre:"
_r = None


def redis():
    """The client, or None without REDIS_URL."""
    global _r
    if _r is None and URL:
        import redis as r
        _r = r.Redis.from_url(URL, decode_responses=True, socket_timeout=5, health_check_interval=30)
    return _r


def enabled():
    return redis() is not None


def get(key):
    v = redis().get(P + key)
    return json.loads(v) if v else None


def put(key, value, ttl):
    redis().set(P + key, json.dumps(value, default=str), ex=int(ttl))


def drop(key):
    redis().delete(P + key)


def digest(value):
    return hashlib.sha256(json.dumps(value, default=str).encode()).hexdigest()[:32]


def claim(key, ttl):
    """True for the first replica to ask, within ttl seconds."""
    return bool(redis().set(P + key, "1", nx=True, ex=int(ttl)))


class Lock:
    """threading.Lock's acquire(blocking=False) / release(), held in Redis so every replica sees it. Expires after
    ttl seconds, so a replica that dies holding it doesn't hold it for ever."""

    def __init__(self, key, ttl):
        self.key, self.ttl, self.token = P + key, int(ttl), None

    def acquire(self, blocking=False):
        token = secrets.token_hex(8)
        if redis().set(self.key, token, nx=True, ex=self.ttl):
            self.token = token
            return True
        return False

    def release(self):
        # ponytail: get-then-delete, not atomic; only wrong if the lock expired and was retaken in between
        if self.token and redis().get(self.key) == self.token:
            redis().delete(self.key)
        self.token = None


def publish(channel, message):
    redis().publish(P + channel, json.dumps(message))


def subscribe(pattern, handle):
    """Call handle(channel without the prefix, message) for each message on channels matching pattern, in a thread."""
    def loop():
        while True:
            try:
                ps = redis().pubsub(ignore_subscribe_messages=True)
                ps.psubscribe(P + pattern)
                for m in ps.listen():
                    try:
                        handle(m["channel"][len(P):], json.loads(m["data"]))
                    except Exception:
                        pass  # one bad message mustn't stop the rest
            except Exception:
                threading.Event().wait(2)  # Redis went away: resubscribe
    threading.Thread(target=loop, daemon=True, name=f"subscribe {pattern}").start()
