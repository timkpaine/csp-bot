"""Tests for room grants."""

import pytest
from csp_gateway.server.middleware.principals import Principal
from pydantic import ValidationError

from csp_bot.audit import AuditLog
from csp_bot.grants import Grant, GrantStore
from csp_bot.persistence import InMemoryStateStore

ALL_VERBS = ["read", "post", "stage", "approve", "edit:own", "delete:own", "edit:any", "delete:any", "admin"]


def _store(*grants: Grant, links: dict[str, str] | None = None, **kwargs) -> GrantStore:
    return GrantStore(list(grants), links or {}, **kwargs)


def _admin(rooms: list[str], principal_id: str = "lead") -> tuple[Grant, Principal]:
    return Grant(subjects=[principal_id], verbs=["admin"], rooms=rooms), Principal(id=principal_id)


def test_room_patterns():
    grants = _store(
        Grant(subjects=["a"], verbs=["post"], rooms=["symphony:ops-alerts"]),
        Grant(subjects=["b"], verbs=["post"], rooms=["symphony:*"]),
        Grant(subjects=["c"], verbs=["post"], rooms=["*"]),
        Grant(subjects=["d"], verbs=["post"], rooms=["symphony:team-*"]),
    )
    assert grants.allows({"a"}, "post", "symphony", "ops-alerts")
    assert not grants.allows({"a"}, "post", "symphony", "S1")
    assert not grants.allows({"a"}, "post", "slack", "ops-alerts")
    assert grants.allows({"b"}, "post", "symphony", "S9")
    assert not grants.allows({"b"}, "post", "slack", "C1")
    assert grants.allows({"c"}, "post", "discord", "123")
    assert grants.allows({"d"}, "post", "symphony", "team-ops")
    assert not grants.allows({"d"}, "post", "symphony", "S4")


def test_subjects():
    grants = _store(links={"svc": "tim"})
    assert grants.subjects_for(Principal(id="svc", groups=["ops"])) == {"svc", "group:ops", "identity:tim"}
    assert grants.subjects_for(Principal(id="other")) == {"other"}


def test_group_and_identity_subjects_are_granted():
    grants = _store(
        Grant(subjects=["group:ops"], verbs=["post"], rooms=["slack:ops"]),
        Grant(subjects=["identity:tim"], verbs=["read"], rooms=["*"]),
        links={"svc": "tim"},
    )
    subjects = grants.subjects_for(Principal(id="svc", groups=["ops"]))
    assert grants.allows(subjects, "post", "slack", "ops")
    assert grants.allows(subjects, "read", "discord", "1")
    assert not grants.allows({"svc"}, "post", "slack", "ops")


def test_verb_implications():
    grants = _store(
        Grant(subjects=["admin"], verbs=["admin"], rooms=["*"]),
        Grant(subjects=["editor"], verbs=["edit:any", "delete:any"], rooms=["*"]),
        Grant(subjects=["poster"], verbs=["post"], rooms=["*"]),
    )
    for verb in ALL_VERBS:
        assert grants.allows({"admin"}, verb, "slack", "C1")
    assert grants.allows({"editor"}, "edit:own", "slack", "C1")
    assert grants.allows({"editor"}, "delete:own", "slack", "C1")
    assert not grants.allows({"poster"}, "stage", "slack", "C1")
    assert not grants.allows({"poster"}, "edit:own", "slack", "C1")


@pytest.mark.parametrize("room", ["ops-alerts", "symphony:", ":ops", "sym*:ops", ""])
def test_invalid_room_pattern_rejected(room):
    with pytest.raises(ValidationError):
        Grant(subjects=["x"], verbs=["post"], rooms=[room])


def test_scoped_admin_grants_within_scope():
    admin_grant, lead = _admin(["symphony:team-*"])
    grants = _store(admin_grant)

    for verbs in (["post"], ["admin"]):
        added = grants.add(Grant(subjects=["anyone"], verbs=verbs, rooms=["symphony:team-ops"]), by=lead)
        assert added in grants.grants()

    for rooms in (["symphony:*"], ["*"], ["slack:team-ops"], ["symphony:team-ops", "symphony:dev"]):
        with pytest.raises(PermissionError):
            grants.add(Grant(subjects=["anyone"], verbs=["post"], rooms=rooms), by=lead)

    # Equal patterns are within scope, including a glob
    grants.add(Grant(subjects=["anyone"], verbs=["read"], rooms=["symphony:team-*"]), by=lead)


def test_non_admin_cannot_grant():
    grants = _store(Grant(subjects=["poster"], verbs=["post"], rooms=["*"]))
    with pytest.raises(PermissionError):
        grants.add(Grant(subjects=["poster"], verbs=["post"], rooms=["slack:ops"]), by=Principal(id="poster"))


def test_only_global_admin_links():
    scoped_grant, scoped = _admin(["symphony:*"], "scoped")
    global_grant, root = _admin(["*"], "root")
    grants = _store(scoped_grant, global_grant)

    with pytest.raises(PermissionError):
        grants.link("svc", "tim", by=scoped)
    assert grants.principal_for_identity("tim") is None

    grants.link("svc", "tim", by=root)
    assert grants.principal_for_identity("tim") == "svc"
    assert "identity:tim" in grants.subjects_for(Principal(id="svc"))


def test_runtime_grants_persist():
    admin_grant, root = _admin(["*"], "root")
    state = InMemoryStateStore()
    grants = _store(admin_grant, store=state)
    added = grants.add(Grant(subjects=["svc"], verbs=["post"], rooms=["slack:ops"]), by=root)
    grants.link("svc", "tim", by=root)

    reloaded = _store(admin_grant, store=state)
    assert added in reloaded.grants()
    assert reloaded.principal_for_identity("tim") == "svc"

    with pytest.raises(PermissionError):
        reloaded.remove(admin_grant.id, by=root)
    reloaded.remove(added.id, by=root)
    assert added not in _store(admin_grant, store=state).grants()


def test_scoped_admin_cannot_remove_wider_grant():
    scoped_grant, scoped = _admin(["symphony:team-*"], "scoped")
    global_grant, root = _admin(["*"], "root")
    grants = _store(scoped_grant, global_grant)
    wide = grants.add(Grant(subjects=["svc"], verbs=["post"], rooms=["symphony:*"]), by=root)
    with pytest.raises(PermissionError):
        grants.remove(wide.id, by=scoped)


def test_grant_changes_are_audited():
    admin_grant, root = _admin(["*"], "root")
    audit = AuditLog()
    grants = _store(admin_grant, audit=audit)

    added = grants.add(Grant(subjects=["svc"], verbs=["post"], rooms=["slack:ops"]), by=root)
    grants.remove(added.id, by=root)
    grants.link("svc", "tim", by=root)
    with pytest.raises(PermissionError):
        grants.add(Grant(subjects=["svc"], verbs=["post"], rooms=["slack:ops"]), by=Principal(id="svc"))
    audit.flush()

    assert [(entry.action, entry.principal, entry.allowed) for entry in audit.entries()] == [
        ("grant", "root", True),
        ("revoke", "root", True),
        ("link", "root", True),
        ("grant", "svc", False),
    ]
    assert audit.entries()[0].ref == added.id


def test_resolved_name_matches_id():
    grants = _store(Grant(subjects=["svc"], verbs=["post"], rooms=["symphony:ops-alerts", "symphony:team-*", "*"]))
    asked = []

    def resolver(backend, room):
        asked.append((backend, room))
        return "S1"

    grants.resolve(resolver)
    assert asked == [("symphony", "ops-alerts")]
    restricted = _store(Grant(subjects=["svc"], verbs=["post"], rooms=["symphony:ops-alerts"]))
    assert not restricted.allows({"svc"}, "post", "symphony", "S1")
    restricted.resolve(lambda backend, room: "S1")
    assert restricted.allows({"svc"}, "post", "symphony", "S1")
    assert not restricted.allows({"svc"}, "post", "symphony", "S2")


def test_only_the_channel_id_matches():
    grants = _store(Grant(subjects=["svc"], verbs=["post"], rooms=["symphony:ops"]))
    grants.resolve(lambda backend, room: "S-OPS")
    assert grants.allows({"svc"}, "post", "symphony", "S-OPS")
    assert not grants.allows({"svc"}, "post", "symphony", "S-SECRET")
    assert not grants.allows({"svc"}, "post", "symphony", "")


def test_add_refuses_an_existing_grant_id():
    lead_grant, lead = _admin(["symphony:team-*"])
    root_grant, root = _admin(["*"], principal_id="root")
    fixed = Grant(id="cfg", subjects=["x"], verbs=["post"], rooms=["symphony:team-a"])
    grants = _store(lead_grant, root_grant, fixed)
    wide = grants.add(Grant(subjects=["svc"], verbs=["post"], rooms=["symphony:*"]), by=root)
    with pytest.raises(ValueError):
        grants.add(Grant(id=wide.id, subjects=["svc"], verbs=["post"], rooms=["symphony:team-a"]), by=lead)
    with pytest.raises(ValueError):
        grants.add(Grant(id="cfg", subjects=["svc"], verbs=["post"], rooms=["symphony:team-a"]), by=lead)
    assert wide in grants.grants()
    assert grants.allows({"svc"}, "post", "symphony", "S1")
