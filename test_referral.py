"""招待コード(インフルエンサー施策の効果測定)のテスト。"""
import re
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from fastapi.testclient import TestClient

import app as app_module
import db
from app import app
from conftest import DEFAULT_TEST_USER_ID

client = TestClient(app)
client.headers["X-Dev-User-Id"] = DEFAULT_TEST_USER_ID  # 管理者(conftestでADMIN_USER_IDSに登録済み)


def _uniq(prefix="R"):
    return f"{prefix}{uuid.uuid4().hex[:8].upper()}"


def _email():
    return f"ref-{uuid.uuid4().hex[:10]}@example.com"


def _create_code(code=None, **overrides):
    body = {"code": code or _uniq(), "influencer_name": "テスト配信者", "reward_plan": "pro", "reward_days": 7}
    body.update(overrides)
    resp = client.post("/admin/referrals", json=body)
    assert resp.status_code == 201, resp.text
    return resp.json()


def _signup(email, code=None, ip="198.51.100.1", device_id=None, platform=None):
    body = {"email": email}
    if code is not None:
        body["referral_code"] = code
    if device_id:
        body["device_id"] = device_id
    if platform:
        body["platform"] = platform
    with patch("app.send_email") as mock_send:
        resp = client.post("/auth/code/signup", json=body, headers={"X-Forwarded-For": ip, "X-Dev-User-Id": ""})
    return resp, mock_send


def _login_token(email, mock_send):
    body = mock_send.call_args.args[2]
    code = next(l.strip() for l in body.splitlines() if re.fullmatch(r"[0-9a-f]{12}", l.strip()))
    resp = client.post("/auth/code/login", json={"email": email, "code": code}, headers={"X-Dev-User-Id": ""})
    assert resp.status_code == 200
    return resp.json()["token"]


def _me(token):
    return client.get("/me", headers={"Authorization": f"Bearer {token}", "X-Dev-User-Id": ""}).json()


def _user_id_for(email):
    return db.get_code_login_by_email(email)["user_id"]


def _stats(code):
    return next(i for i in client.get("/admin/referrals").json()["items"] if i["code"] == code)


# --- コードの管理(管理者) ---


def test_admin_creates_code_normalized_to_uppercase():
    code = _uniq().lower()
    created = _create_code(code)
    assert created["code"] == code.upper()
    assert created["reward_plan"] == "pro" and created["reward_days"] == 7


def test_admin_cannot_create_duplicate_code():
    code = _create_code()["code"]
    resp = client.post("/admin/referrals", json={"code": code.lower(), "influencer_name": "別の人"})
    assert resp.status_code == 409


def test_admin_rejects_invalid_code_and_reward():
    assert client.post("/admin/referrals", json={"code": "a!", "influencer_name": "x"}).status_code == 400
    bad_plan = {"code": _uniq(), "influencer_name": "x", "reward_plan": "ultra", "reward_days": 7}
    assert client.post("/admin/referrals", json=bad_plan).status_code == 400
    plan_without_days = {"code": _uniq(), "influencer_name": "x", "reward_plan": "pro", "reward_days": 0}
    assert client.post("/admin/referrals", json=plan_without_days).status_code == 400


def test_non_admin_cannot_manage_codes():
    headers = {"X-Dev-User-Id": "not-an-admin-user"}
    assert client.get("/admin/referrals", headers=headers).status_code == 403
    assert client.post("/admin/referrals", json={"code": _uniq(), "influencer_name": "x"}, headers=headers).status_code == 403
    assert client.get("/admin/referrals.csv", headers=headers).status_code == 403


def test_disable_and_enable_code():
    code = _create_code()["code"]
    assert client.post(f"/admin/referrals/{code.lower()}/disable").json()["disabled_at"]
    assert client.get("/referral/validate", params={"code": code}).status_code == 400
    assert client.post(f"/admin/referrals/{code}/enable").json()["disabled_at"] is None
    assert client.get("/referral/validate", params={"code": code}).status_code == 200
    assert client.post("/admin/referrals/NOPE-NOPE/disable").status_code == 404


# --- 検証 ---


def test_validate_is_case_insensitive_and_returns_reward():
    code = _create_code()["code"]
    resp = client.get("/referral/validate", params={"code": f"  {code.lower()} "})
    assert resp.status_code == 200
    assert resp.json() == {"code": code, "reward_plan": "pro", "reward_days": 7}


def test_validate_rejects_unknown_expired_and_disabled_codes_with_clear_messages():
    unknown = client.get("/referral/validate", params={"code": "NO-SUCH-CODE"})
    assert unknown.status_code == 400 and "存在しません" in unknown.json()["detail"]

    expired = _create_code(expires_at="2020-01-01")["code"]
    resp = client.get("/referral/validate", params={"code": expired})
    assert resp.status_code == 400 and "有効期限" in resp.json()["detail"]

    disabled = _create_code()["code"]
    client.post(f"/admin/referrals/{disabled}/disable")
    resp = client.get("/referral/validate", params={"code": disabled})
    assert resp.status_code == 400 and "使えません" in resp.json()["detail"]

    malformed = client.get("/referral/validate", params={"code": "日本語"})
    assert malformed.status_code == 400 and "形式" in malformed.json()["detail"]


def test_date_only_expiry_is_valid_through_that_day_in_japan():
    tomorrow = (datetime.now(timezone(timedelta(hours=9))) + timedelta(days=1)).date().isoformat()
    code = _create_code(expires_at=tomorrow)["code"]
    assert client.get("/referral/validate", params={"code": code}).status_code == 200


# --- クリック ---


def test_click_is_counted_only_for_valid_codes():
    code = _create_code()["code"]
    assert client.post("/referral/click", json={"code": code.lower(), "device_id": "device-abc-123"}).json()["valid"]
    assert client.post("/referral/click", json={"code": code}).json()["valid"]
    assert client.post("/referral/click", json={"code": "NO-SUCH-CODE"}).json()["valid"] is False
    assert _stats(code)["clicks"] == 2


# --- 新規登録(メール)での紐づけと特典 ---


def test_signup_with_code_attaches_referral_and_grants_trial():
    code = _create_code()["code"]
    email = _email()
    resp, mock_send = _signup(email, code.lower(), ip="198.51.100.10")
    assert resp.status_code == 200

    user = db.get_user_referral(_user_id_for(email))
    assert user["referral_code"] == code and user["referral_flag"] is None
    me = _me(_login_token(email, mock_send))
    assert me["plan"] == "pro"
    assert me["trial_until"]
    assert me["tokens_quota"] == app_module.PLAN_TOKEN_QUOTAS["pro"]
    assert _stats(code)["signups"] == 1


def test_signup_with_invalid_code_is_rejected_before_creating_account():
    email = _email()
    resp, mock_send = _signup(email, "NO-SUCH-CODE")
    assert resp.status_code == 400 and "存在しません" in resp.json()["detail"]
    assert db.get_code_login_by_email(email) is None
    mock_send.assert_not_called()


def test_signup_without_code_has_no_referral():
    email = _email()
    resp, mock_send = _signup(email)
    assert resp.status_code == 200
    assert db.get_user_referral(_user_id_for(email))["referral_code"] is None
    me = _me(_login_token(email, mock_send))
    assert me["plan"] == "free" and me["trial_until"] is None


def test_owner_cannot_use_own_code():
    owner = _email()
    code = _create_code(owner_email=owner.upper())["code"]
    resp, _ = _signup(owner, code)
    assert resp.status_code == 400 and "ご自身" in resp.json()["detail"]
    assert db.get_code_login_by_email(owner) is None


def test_existing_account_signing_up_again_does_not_get_a_code_attached():
    email = _email()
    _signup(email)
    code = _create_code()["code"]
    resp, _ = _signup(email, code)
    assert resp.status_code == 200  # 登録済みかどうかを漏らさないよう、成功と同じ応答
    assert db.get_user_referral(_user_id_for(email))["referral_code"] is None


# --- 登録直後の紐づけ(Apple/Google等) ---


def _oauth_user(created_ago=timedelta(0)):
    user_id = f"google:{uuid.uuid4().hex}"
    db.upsert_user(user_id, _email())
    if created_ago:
        with db._connect() as conn:
            conn.execute(
                "UPDATE users SET created_at = ? WHERE id = ?",
                ((datetime.now(timezone.utc) - created_ago).isoformat(), user_id),
            )
    return user_id


def test_apply_attaches_once_and_cannot_be_changed():
    code = _create_code()["code"]
    other = _create_code()["code"]
    user_id = _oauth_user()
    headers = {"X-Dev-User-Id": user_id, "X-Forwarded-For": "198.51.100.20"}

    first = client.post("/referral/apply", json={"code": code}, headers=headers)
    assert first.status_code == 200 and first.json()["reward_plan"] == "pro"
    second = client.post("/referral/apply", json={"code": other}, headers=headers)
    assert second.status_code == 409
    assert db.get_user_referral(user_id)["referral_code"] == code


def test_apply_rejected_for_accounts_older_than_the_window():
    code = _create_code()["code"]
    user_id = _oauth_user(created_ago=timedelta(days=2))
    resp = client.post("/referral/apply", json={"code": code}, headers={"X-Dev-User-Id": user_id})
    assert resp.status_code == 403
    assert db.get_user_referral(user_id)["referral_code"] is None


def test_apply_requires_login():
    resp = client.post("/referral/apply", json={"code": "ANY"}, headers={"X-Dev-User-Id": ""})
    assert resp.status_code == 401


# --- 不正対策 ---


def test_signup_from_owner_ip_is_flagged_without_reward():
    owner_email = _email()
    owner_id = f"google:{uuid.uuid4().hex}"
    db.upsert_user(owner_id, owner_email)
    db.record_security_event("login_success", owner_id, "Google", ip_address="203.0.113.77")
    code = _create_code(owner_email=owner_email)["code"]

    email = _email()
    resp, mock_send = _signup(email, code, ip="203.0.113.77")
    assert resp.status_code == 200
    assert db.get_user_referral(_user_id_for(email))["referral_flag"] == "owner_ip"
    assert _me(_login_token(email, mock_send))["plan"] == "free"
    stats = _stats(code)
    assert stats["signups"] == 1 and stats["flagged_signups"] == 1


def test_many_signups_from_same_ip_are_flagged(monkeypatch):
    monkeypatch.setattr(app_module, "REFERRAL_BURST_LIMIT", 2)
    code = _create_code()["code"]
    ip = f"192.0.2.{uuid.uuid4().int % 250}"
    emails = [_email() for _ in range(3)]
    for email in emails:
        assert _signup(email, code, ip=ip)[0].status_code == 200
    flags = [db.get_user_referral(_user_id_for(e))["referral_flag"] for e in emails]
    assert flags == [None, None, "ip_burst"]


def test_many_signups_from_same_device_are_flagged(monkeypatch):
    monkeypatch.setattr(app_module, "REFERRAL_BURST_LIMIT", 1)
    code = _create_code()["code"]
    device = f"dev-{uuid.uuid4().hex}"
    first, second = _email(), _email()
    _signup(first, code, ip="198.51.100.31", device_id=device)
    _signup(second, code, ip="198.51.100.32", device_id=device)
    assert db.get_user_referral(_user_id_for(first))["referral_flag"] is None
    assert db.get_user_referral(_user_id_for(second))["referral_flag"] == "device_burst"


def test_ios_reward_can_be_switched_off(monkeypatch):
    monkeypatch.setattr(app_module, "REFERRAL_IN_IOS_APP", False)
    code = _create_code()["code"]
    email = _email()
    resp, mock_send = _signup(email, code, ip="198.51.100.40", platform="ios")
    assert resp.status_code == 200
    assert db.get_user_referral(_user_id_for(email))["referral_code"] == code  # 計測はする
    assert _me(_login_token(email, mock_send))["plan"] == "free"  # 特典は付けない
    assert client.get("/referral/config").json() == {"ios_enabled": False}


# --- 特典の期限と課金プランとの関係 ---


def test_trial_expires_back_to_free_and_paid_plan_takes_precedence():
    user_id = _oauth_user()
    past = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
    db.grant_trial(user_id, "pro", past)
    assert db.get_or_create_entitlement(user_id)["plan"] == "free"

    future = (datetime.now(timezone.utc) + timedelta(days=7)).isoformat()
    db.grant_trial(user_id, "max", future)
    assert db.get_or_create_entitlement(user_id)["plan"] == "max"
    db.set_plan(user_id, "pro", "stripe")
    entitlement = db.get_or_create_entitlement(user_id)
    assert entitlement["plan"] == "pro" and entitlement["trial_until"] is None


# --- 有料転換と売上(Webhook) ---


def _referred_stripe_user(code):
    user_id = _oauth_user()
    client.post("/referral/apply", json={"code": code}, headers={"X-Dev-User-Id": user_id, "X-Forwarded-For": "198.51.100.50"})
    customer = f"cus_{uuid.uuid4().hex[:10]}"
    db.set_stripe_customer(user_id, customer)
    return user_id, customer


def _stripe_invoice(customer, invoice_id, amount=1399, livemode=True):
    return {
        "id": f"evt_{uuid.uuid4().hex[:8]}",
        "type": "invoice.paid",
        "livemode": livemode,
        "data": {"object": {"id": invoice_id, "customer": customer, "amount_paid": amount, "currency": "jpy"}},
    }


def test_stripe_invoice_paid_counts_conversion_and_revenue_once(monkeypatch):
    monkeypatch.setattr(app_module, "STRIPE_WEBHOOK_SECRET", "whsec_fake")
    code = _create_code()["code"]
    _, customer = _referred_stripe_user(code)
    event = _stripe_invoice(customer, "in_001")
    with patch("app.stripe.Webhook.construct_event", return_value=event):
        assert client.post("/billing/webhook", data=b"{}", headers={"stripe-signature": "x"}).status_code == 200
        client.post("/billing/webhook", data=b"{}", headers={"stripe-signature": "x"})  # 再送
    renewal = _stripe_invoice(customer, "in_002")
    with patch("app.stripe.Webhook.construct_event", return_value=renewal):
        client.post("/billing/webhook", data=b"{}", headers={"stripe-signature": "x"})

    stats = _stats(code)
    assert stats["conversions"] == 1  # 同じ人の更新は転換数に重ねて数えない
    assert stats["revenue"] == {"JPY": 2798}


def test_stripe_test_mode_payments_are_not_counted(monkeypatch):
    monkeypatch.setattr(app_module, "STRIPE_WEBHOOK_SECRET", "whsec_fake")
    code = _create_code()["code"]
    _, customer = _referred_stripe_user(code)
    with patch("app.stripe.Webhook.construct_event", return_value=_stripe_invoice(customer, "in_t1", livemode=False)):
        client.post("/billing/webhook", data=b"{}", headers={"stripe-signature": "x"})
    assert _stats(code)["conversions"] == 0


def test_payments_by_non_referred_users_are_ignored():
    user_id = _oauth_user()
    assert db.record_referral_payment("stripe:in_x", user_id, "stripe", "pro", 1399, "jpy") is False


def _rc(event_type, user_id, environment="PRODUCTION", price=1399):
    monkey_payload = {
        "event": {
            "id": uuid.uuid4().hex,
            "type": event_type,
            "app_user_id": user_id,
            "product_id": "com.thynora.app.pro.monthly",
            "price_in_purchased_currency": price,
            "currency": "JPY",
            "environment": environment,
        }
    }
    return client.post("/billing/revenuecat/webhook", json=monkey_payload, headers={"Authorization": "rc-secret"})


def test_revenuecat_purchase_counts_and_sandbox_is_excluded(monkeypatch):
    monkeypatch.setattr(app_module, "REVENUECAT_WEBHOOK_AUTH", "rc-secret")
    code = _create_code()["code"]
    buyer = _oauth_user()
    client.post("/referral/apply", json={"code": code}, headers={"X-Dev-User-Id": buyer, "X-Forwarded-For": "198.51.100.60"})
    tester = _oauth_user()
    client.post("/referral/apply", json={"code": code}, headers={"X-Dev-User-Id": tester, "X-Forwarded-For": "198.51.100.61"})

    assert _rc("INITIAL_PURCHASE", buyer).status_code == 200
    assert _rc("INITIAL_PURCHASE", tester, environment="SANDBOX").status_code == 200

    stats = _stats(code)
    assert stats["signups"] == 2
    assert stats["conversions"] == 1
    assert stats["revenue"] == {"JPY": 1399}


# --- CSV ---


def test_csv_export_has_bom_header_and_rows():
    code = _create_code(influencer_name="CSV配信者")["code"]
    client.post("/referral/click", json={"code": code})
    resp = client.get("/admin/referrals.csv")
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/csv")
    text = resp.content.decode("utf-8")
    assert text.startswith("﻿code,influencer_name")
    row = next(line for line in text.splitlines() if line.startswith(code))
    assert "CSV配信者" in row and ",1," in row
