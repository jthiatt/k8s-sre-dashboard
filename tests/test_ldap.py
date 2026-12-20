"""Groups from LDAP, against ldap3's in-memory mock directory (real filters, no server)."""
import pytest
from ldap3 import MOCK_SYNC, Connection, Server

from dashboard import auth, ldap
from dashboard.app import app

BASE = "dc=acme,dc=io"
ADMIN = "cn=reader,dc=acme,dc=io"


def directory(memberof=True):
    conn = Connection(Server("mock"), user=ADMIN, password="pw", client_strategy=MOCK_SYNC)
    conn.strategy.add_entry(ADMIN, {"userPassword": "pw", "objectClass": "person"})
    people = {"ana": ["ENG_DEVS", "eng-all"], "bob": ["FINANCE"], "x(y)": ["ODD"]}
    for uid, gs in people.items():
        attrs = {"objectClass": ["inetOrgPerson"], "uid": uid, "mail": f"{uid}@acme.io", "cn": uid}
        if memberof:
            attrs["memberOf"] = [f"cn={g},ou=groups,{BASE}" for g in gs]
        conn.strategy.add_entry(f"uid={uid},ou=people,{BASE}", attrs)
    for g in {g for gs in people.values() for g in gs}:
        conn.strategy.add_entry(f"cn={g},ou=groups,{BASE}", {"objectClass": "groupOfNames", "cn": g,
                                "member": [f"uid={u},ou=people,{BASE}" for u, gs in people.items() if g in gs]})
    conn.strategy.add_entry(f"uid=twin,ou=people,{BASE}", {"objectClass": "inetOrgPerson", "uid": "twin", "mail": "dup@acme.io"})
    conn.strategy.add_entry(f"uid=twin2,ou=people,{BASE}", {"objectClass": "inetOrgPerson", "uid": "twin2", "mail": "dup@acme.io"})
    conn.bind()
    return conn


@pytest.fixture
def on(monkeypatch):
    monkeypatch.setattr(ldap, "ENABLED", True)
    monkeypatch.setattr(ldap, "USER_BASE", f"ou=people,{BASE}")
    monkeypatch.setattr(ldap, "_cache", {})
    monkeypatch.setattr(ldap, "_state", {"error": None, "at": None})
    monkeypatch.setattr(ldap, "_connect", directory)
    return monkeypatch


def test_memberof_by_email_or_name(on):
    assert ldap.lookup("ana@acme.io") == ["ENG_DEVS", "eng-all"]
    assert ldap.lookup("ana") == ["ENG_DEVS", "eng-all"]  # an htpasswd user, by uid
    assert ldap.lookup("bob@acme.io") == ["FINANCE"]
    assert ldap.lookup("nobody@acme.io") == []
    assert ldap.lookup("dup@acme.io") == []  # two people match: nobody's groups rather than the wrong ones
    assert ldap.lookup("*") == [] and ldap.lookup("x(y)") == ["ODD"]  # filter characters are escaped


def test_group_search_instead_of_memberof(on):
    on.setattr(ldap, "_connect", lambda: directory(memberof=False))
    assert ldap.lookup("ana@acme.io") == []
    on.setattr(ldap, "GROUP_BASE", f"ou=groups,{BASE}")
    on.setattr(ldap, "GROUP_FILTER", "(member={dn})")
    assert ldap.lookup("ana@acme.io") == ["ENG_DEVS", "eng-all"]


def test_cached_and_stale_while_down(on):
    calls = []
    on.setattr(ldap, "lookup", lambda u: calls.append(u) or ["ENG_DEVS"])
    assert ldap.groups("Ana@acme.io") == ["ENG_DEVS"] and ldap.groups("ana@acme.io") == ["ENG_DEVS"] and len(calls) == 1

    def down(u):
        raise ConnectionError("ldap.acme.io:636 unreachable")
    on.setattr(ldap, "lookup", down)
    on.setattr(ldap, "CACHE_SECONDS", 0)
    assert ldap.groups("ana@acme.io") == ["ENG_DEVS"]  # the last answer, for a while
    assert "unreachable" in ldap.status()["error"]
    assert ldap.groups("bob@acme.io") == []  # no answer yet: none
    on.setattr(ldap, "STALE_SECONDS", 0)
    assert ldap.groups("ana@acme.io") == []


def test_off_by_default():
    assert not ldap.ENABLED and ldap.groups("ana@acme.io") == []
    assert ldap._cn("cn=ENG_DEVS,ou=groups,dc=acme,dc=io") == "ENG_DEVS" and ldap._cn("ou=x,dc=y") == "ou=x,dc=y"
    assert ldap._cn("not a dn") == "not a dn"


def test_an_ldap_group_gives_a_team_its_namespace(on, monkeypatch, tmp_path):
    """ENG_DEVS in LDAP, nothing from the sign-in proxy: a developer in the engineering team's namespace."""
    monkeypatch.setattr(auth, "AUTH_PROXY", True)
    monkeypatch.setattr(auth, "POLICY", auth.parse({"teams": {"engineering": ["shop"]}, "bindings": [
        {"role": "developer", "groups": ["ENG_DEVS"], "teams": ["engineering"]}, {"role": "observer", "groups": ["FINANCE"]},
        {"role": "admin", "groups": ["sre-admins"]}]}))
    c = app.test_client()
    me = c.get("/api/me", headers={"X-Forwarded-Email": "ana@acme.io"}).json
    assert me["roles"] == ["developer"] and me["ldap_groups"] == ["ENG_DEVS", "eng-all"] and me["scope"] == ["*/shop"]
    assert {w["namespace"] for w in c.get("/api/workloads", headers={"X-Forwarded-Email": "ana@acme.io"}).json["workloads"]} == {"shop"}
    me = c.get("/api/me", headers={"X-Forwarded-Email": "bob@acme.io", "X-Forwarded-Groups": "x"}).json
    assert me["roles"] == ["observer"] and me["groups"] == ["x", "FINANCE"]
    r = c.post("/api/access/check", json={"user": "ana@acme.io"}, headers={"X-Forwarded-Email": "root@acme.io", "X-Forwarded-Groups": "sre-admins"})
    assert r.json["roles"] == ["developer"] and r.json["ldap_groups"] == ["ENG_DEVS", "eng-all"]
    page = c.get("/api/access", headers={"X-Forwarded-Email": "root@acme.io", "X-Forwarded-Groups": "sre-admins"}).json
    assert page["ldap"]["enabled"] is True


def test_local_part_only_for_trusted_domains(on):
    """{local} ignores the domain: ana@anywhere mustn't get the directory's ana (#108)."""
    assert ldap.lookup("ana@gmail.com") == []  # the default filter matches the whole sign-in only
    on.setattr(ldap, "USER_FILTER", "(|(mail={user})(uid={local}))")  # an AD-style logon-name filter
    on.setattr(ldap, "DOMAINS", set())
    assert ldap.lookup("ana@evil.example") == [] and ldap.lookup("ana") == ["ENG_DEVS", "eng-all"]
    on.setattr(ldap, "DOMAINS", {"acme.io", "acme.dev"})
    assert ldap.lookup("ana@acme.dev") == ["ENG_DEVS", "eng-all"] and ldap.lookup("ana@ACME.io") == ["ENG_DEVS", "eng-all"]
    assert ldap.lookup("ana@evil.example") == []
