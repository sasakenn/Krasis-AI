"""登録せずに試す「ゲスト」(App Store審査 5.1.1(v) 対応)のテスト。"""
import uuid
from unittest.mock import patch

from fastapi.testclient import TestClient

import app as app_module
import db
from app import app

client = TestClient(app)


def _guest(ip=None):
    headers = {"X-Forwarded-For": ip or f"198.18.{uuid.uuid4().int % 250}.{uuid.uuid4().int % 250}"}
    return client.post("/auth/guest", headers=headers)


def _auth(token):
    return {"Authorization": f"Bearer {token}"}


def test_guest_gets_a_token_without_email_and_a_small_quota():
    resp = _guest()
    assert resp.status_code == 200
    me = client.get("/me", headers=_auth(resp.json()["token"])).json()
    assert me["plan"] == "guest"
    assert me["is_guest"] is True
    assert me["tokens_quota"] == app_module.PLAN_TOKEN_QUOTAS["guest"]
    assert me["tokens_quota"] < app_module.PLAN_TOKEN_QUOTAS["free"]


def test_guest_can_use_ai_features():
    token = _guest().json()["token"]
    fake = {"body": "本文", "_token_usage": {"input_tokens": 10, "output_tokens": 20}}
    with patch("app.generate_paper_body", return_value=fake):
        resp = client.post(
            "/generate/body",
            json={"title": "題", "sections": [{"heading": "背景", "purpose": "p", "literature": []}]},
            headers=_auth(token),
        )
    assert resp.status_code == 200
    assert client.get("/me", headers=_auth(token)).json()["tokens_used"] == 30


def test_guest_creation_is_limited_per_ip(monkeypatch):
    monkeypatch.setattr(app_module, "GUEST_SIGNUPS_PER_IP_PER_DAY", 2)
    ip = f"198.19.{uuid.uuid4().int % 250}.1"
    assert _guest(ip).status_code == 200
    assert _guest(ip).status_code == 200
    resp = _guest(ip)
    assert resp.status_code == 429
    assert "メールアドレスで登録" in resp.json()["detail"]


def test_guest_can_delete_its_account():
    token = _guest().json()["token"]
    user_id = app_module.decode_app_token(token)[0]
    assert client.delete("/me", headers=_auth(token)).json() == {"deleted": True}
    assert not db.user_exists(user_id)


def test_guest_returns_to_guest_quota_after_a_subscription_ends():
    token = _guest().json()["token"]
    user_id = app_module.decode_app_token(token)[0]
    db.set_plan(user_id, "pro", "apple")
    assert db.get_or_create_entitlement(user_id)["plan"] == "pro"
    db.set_plan(user_id, "free")
    entitlement = db.get_or_create_entitlement(user_id)
    assert entitlement["plan"] == "guest" and entitlement["plan_source"] is None


def test_guest_cannot_apply_invite_codes():
    token = _guest().json()["token"]
    resp = client.post("/referral/apply", json={"code": "ANYCODE"}, headers=_auth(token))
    assert resp.status_code == 403


def test_registered_users_are_not_guests():
    me = client.get("/me", headers={"X-Dev-User-Id": "some-registered-user"}).json()
    assert me["is_guest"] is False
