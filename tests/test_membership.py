from app.membership import subscription_observation
from app.store import Store


def test_subscription_fields_are_identity_bound_and_independent_of_credit():
    data = {"uid": "42", "flag": True, "cur_vip_level": "standard", "cur_level_end_time": 1797371770,
            "vip_levels": [{"level": "standard", "begin_time": 1794779773000, "end_time": 1797371770}],
            "authkey": "never-persist"}
    assert subscription_observation(data, "42", 7) == {
        "active": True, "level": "standard", "starts_at": 1794779773, "expires_at": 1797371770, "checked_at": 7}
    assert subscription_observation(data, "other", 7) is None
    assert subscription_observation({"uid": "42", "credit": 8000}, "42", 7) is None
    free = subscription_observation({"uid": "42", "flag": False}, "42", 7)
    assert free["active"] is False and free["expires_at"] is None


def test_membership_survives_failed_or_stale_observation_and_clears_on_identity_change(tmp_path):
    store = Store(str(tmp_path / "pip.db"))
    acc = store.upsert_account({"name": "user", "cdp_port": 18888})
    assert acc["membership"] is None
    active = {"active": True, "level": "standard", "starts_at": None, "expires_at": None, "checked_at": 3}
    store.update_account(acc["id"], {}, login_identity="42", membership=active)
    store.update_account(acc["id"], {}, membership={**active, "active": False, "checked_at": 2})
    assert store.update_account(acc["id"], {}, membership=None)["membership"] == active
    assert store.update_account(acc["id"], {}, login_identity="43")["membership"] is None
    store.update_account(acc["id"], {}, membership=active)
    assert store.upsert_account({"name": "user", "cdp_port": 19999})["membership"] is None
