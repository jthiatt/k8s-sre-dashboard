"""Groups from LDAP (Active Directory, OpenLDAP, FreeIPA...), added to the ones the sign-in proxy sends. For sign-in
that doesn't carry LDAP groups (basic auth, GitHub, Google), so a binding can name ENG_DEVS either way.

  LDAP_URL=ldaps://ldap.acme.io          LDAP_BIND_DN, LDAP_BIND_PASSWORD: a read-only service account
  LDAP_USER_BASE=ou=people,dc=acme,dc=io
  LDAP_USER_FILTER=(|(mail={user})(userPrincipalName={user})(uid={user}))
      {user}: who signed in (an email, or a name); {local}: the part before @, which ignores the domain, so it's
      used only for sign-ins from LDAP_DOMAINS (comma-separated, e.g. acme.io) and names without one (basic auth):
      anyone else gets no LDAP groups from a filter with {local} (#108). (sAMAccountName={local}) for AD logons.

The user's groups are their memberOf (Active Directory; OpenLDAP with the memberof overlay) or, with LDAP_GROUP_BASE,
the groups whose LDAP_GROUP_FILTER names them ({dn}: the user's DN, {uid}: their uid). A group is known by its cn.
Answers are cached per user for LDAP_CACHE_SECONDS; while LDAP is unreachable the last answer is used for up to an hour,
then none (so access falls back to the proxy's groups, never widens).
"""
import os
import ssl
import threading
import time

URL = os.environ.get("LDAP_URL", "")
ENABLED = bool(URL)
BIND_DN = os.environ.get("LDAP_BIND_DN", "")
BIND_PASSWORD = os.environ.get("LDAP_BIND_PASSWORD", "")
USER_BASE = os.environ.get("LDAP_USER_BASE", "")
USER_FILTER = os.environ.get("LDAP_USER_FILTER") or "(|(mail={user})(userPrincipalName={user})(uid={user}))"
DOMAINS = {d.strip().lower() for d in os.environ.get("LDAP_DOMAINS", "").split(",") if d.strip()}
GROUP_ATTR = os.environ.get("LDAP_GROUP_ATTR") or "memberOf"
GROUP_BASE = os.environ.get("LDAP_GROUP_BASE", "")
GROUP_FILTER = os.environ.get("LDAP_GROUP_FILTER") or "(|(member={dn})(uniqueMember={dn})(memberUid={uid}))"
START_TLS = os.environ.get("LDAP_START_TLS", "").lower() in ("1", "true", "yes")
CA_FILE = os.environ.get("LDAP_CA_FILE", "")
CACHE_SECONDS = int(os.environ.get("LDAP_CACHE_SECONDS") or 300)
STALE_SECONDS = 3600

_cache, _lock = {}, threading.Lock()
_state = {"error": None, "at": None}


def _connect():
    from ldap3 import AUTO_BIND_NO_TLS, AUTO_BIND_TLS_BEFORE_BIND, NONE, Connection, Server, Tls
    tls = Tls(validate=ssl.CERT_REQUIRED, ca_certs_file=CA_FILE or None)
    server = Server(URL, get_info=NONE, connect_timeout=5, tls=tls)
    return Connection(server, BIND_DN or None, BIND_PASSWORD or None, receive_timeout=10, raise_exceptions=True,
                      auto_bind=AUTO_BIND_TLS_BEFORE_BIND if START_TLS else AUTO_BIND_NO_TLS, read_only=True)


def _cn(dn):
    """cn=ENG_DEVS,ou=groups,dc=acme,dc=io -> ENG_DEVS (anything else: the DN as it is)."""
    from ldap3.utils.dn import parse_dn
    try:
        attr, value, _ = parse_dn(dn)[0]
        return value if attr.lower() == "cn" else dn
    except Exception:
        return dn


def _first(v):
    """LDAP attributes come back as a list or a single value."""
    return (v[0] if v else None) if isinstance(v, list) else v


def _entries(conn):
    return [r for r in conn.response or [] if r.get("type") == "searchResEntry"]


def lookup(user):
    """The user's group names, straight from LDAP. Raises when LDAP can't be reached or refuses the bind."""
    from ldap3.utils.conv import escape_filter_chars as esc
    _, at, domain = user.partition("@")
    if "{local}" in USER_FILTER and at and domain.lower() not in DOMAINS:
        return []  # ana@anywhere would be the directory's ana
    with _connect() as conn:
        conn.search(USER_BASE, USER_FILTER.format(user=esc(user), local=esc(user.split("@")[0])),
                    attributes=[GROUP_ATTR, "uid"], size_limit=2)
        found = _entries(conn)
        if len(found) != 1:  # nobody, or ambiguous: no groups rather than someone else's
            return []
        dn, attrs = found[0]["dn"], found[0]["attributes"]
        if not GROUP_BASE:
            return sorted({_cn(g) for g in attrs.get(GROUP_ATTR) or []})
        uid = _first(attrs.get("uid")) or user.split("@")[0]
        conn.search(GROUP_BASE, GROUP_FILTER.format(dn=esc(dn), uid=esc(uid), user=esc(user)), attributes=["cn"])
        return sorted({_first(r["attributes"].get("cn")) or _cn(r["dn"]) for r in _entries(conn)})


def groups(user):
    """Cached lookup(user); [] when LDAP is off, or down with no recent answer."""
    if not ENABLED or not user:
        return []
    key, now = user.lower(), time.time()
    with _lock:
        hit = _cache.get(key)
    if hit and now - hit[0] < CACHE_SECONDS:
        return hit[1]
    try:
        found = lookup(user)
        _state["error"] = None
    except Exception as e:
        _state.update(error=f"{type(e).__name__}: {e}"[:300], at=now)
        return hit[1] if hit and now - hit[0] < STALE_SECONDS else []
    with _lock:
        _cache[key] = (now, found)
        if len(_cache) > 2000:
            _cache.pop(min(_cache, key=lambda k: _cache[k][0]))
    return found


def status():
    return {"enabled": ENABLED, "url": URL or None, "error": _state["error"]}
