from unittest.mock import patch

import models.database as db_mod
from api.auth import reset_rate_limiter


class _MockResponse:
    def __init__(self, status_code: int, payload: dict):
        self.status_code = status_code
        self._payload = payload
        self.content = b"{}"

    @property
    def ok(self) -> bool:
        return 200 <= self.status_code < 300

    def json(self) -> dict:
        return self._payload


def test_integrations_encrypt_secrets_validate_ssrf_and_sync_idempotently(client, make_auth_headers):
    headers = make_auth_headers("int_owner@example.com")

    # SSRF / localhost domain must be blocked
    bad = client.post(
        "/api/bam/integrations/connect",
        headers=headers,
        json={"platform": "shopify", "config": {"store_domain": "127.0.0.1", "api_key": "shpat_secret_123456"}},
    )
    assert bad.status_code == 400

    # Connect Shopify & Stripe with secret tokens
    raw_shopify_token = "shpat_live_9876543210abcd"
    ok_shop = client.post(
        "/api/bam/integrations/connect",
        headers=headers,
        json={
            "platform": "shopify",
            "config": {"store_domain": "https://luxury-goods.myshopify.com/admin", "api_key": raw_shopify_token},
        },
    )
    assert ok_shop.status_code == 200, ok_shop.text
    shop_resp = ok_shop.json()["config"]
    assert shop_resp["store_domain"] == "luxury-goods.myshopify.com"
    assert "api_key" not in shop_resp
    assert "api_key_enc" not in shop_resp
    assert shop_resp["api_key_masked"] == "shpa••••abcd"

    # Verify DB never stores raw plaintext secret
    with db_mod.SessionLocal() as sess:
        setting = sess.query(db_mod.IntegrationSetting).filter(
            db_mod.IntegrationSetting.platform == "shopify",
            db_mod.IntegrationSetting.is_connected == 1,
        ).order_by(db_mod.IntegrationSetting.id.desc()).first()
        assert setting is not None
        assert "api_key" not in setting.config
        assert "api_key_enc" in setting.config
        assert raw_shopify_token not in str(setting.config)

    # Verify GET never exposes raw or encrypted values
    listed = client.get("/api/bam/integrations", headers=headers).json()
    assert listed["shopify"]["connected"] is True
    assert "api_key_enc" not in listed["shopify"]["config"]
    assert raw_shopify_token not in str(listed)

    # Mock real Shopify Orders API sync and verify idempotency across 2 calls
    fake_shopify_payload = {
        "orders": [
            {
                "id": 9001,
                "created_at": "2026-04-01T10:15:00Z",
                "total_price": "249.50",
                "financial_status": "paid",
                "customer": {"id": 44, "first_name": "Ada", "last_name": "Lovelace"},
                "line_items": [{"sku": "SKU-9001", "title": "Watch", "product_type": "accessories", "quantity": 2}],
            }
        ]
    }
    with patch("api.bam.requests.get", return_value=_MockResponse(200, fake_shopify_payload)) as mock_get:
        sync1 = client.post("/api/bam/integrations/sync", headers=headers, json={"platform": "shopify"})
        assert sync1.status_code == 200, sync1.text
        assert sync1.json()["imported"] == 1
        assert sync1.json()["skipped_duplicates"] == 0
        # Verify decrypted token was sent in upstream header
        assert mock_get.call_args.kwargs["headers"]["X-Shopify-Access-Token"] == raw_shopify_token

        sync2 = client.post("/api/bam/integrations/sync", headers=headers, json={"platform": "shopify"})
        assert sync2.status_code == 200
        assert sync2.json()["imported"] == 0
        assert sync2.json()["skipped_duplicates"] == 1

    ov = client.get("/api/analytics/overview", headers=headers).json()
    assert abs(ov["kpis"]["total_revenue"] - 249.50) < 0.01

    # Mock Stripe sync as well
    raw_stripe_sk = "sk_test_51ABCDE12345WXYZ"
    client.post(
        "/api/bam/integrations/connect",
        headers=headers,
        json={"platform": "stripe", "config": {"publishable_key": "pk_test_123", "secret_key": raw_stripe_sk}},
    )
    fake_stripe_payload = {
        "data": [
            {
                "id": "ch_12345",
                "paid": True,
                "status": "succeeded",
                "amount": 15000,
                "amount_refunded": 0,
                "created": 1775000000,
                "description": "Pro Subscription",
                "metadata": {"category": "subscriptions", "sku": "PRO-YR"},
            }
        ]
    }
    with patch("api.bam.requests.get", return_value=_MockResponse(200, fake_stripe_payload)):
        sync_st = client.post("/api/bam/integrations/sync", headers=headers, json={"platform": "stripe"})
        assert sync_st.status_code == 200
        assert sync_st.json()["imported"] == 1


def test_internal_otp_secret_and_auth_rate_limiting(client, monkeypatch):
    monkeypatch.setenv("INTERNAL_OTP_SECRET", "top-secret-bridge-token")

    no_hdr = client.post("/api/auth/create-otp", json={"email": "sec1@example.com"})
    assert no_hdr.status_code == 403

    bad_hdr = client.post(
        "/api/auth/create-otp",
        headers={"X-Internal-Secret": "wrong"},
        json={"email": "sec1@example.com"},
    )
    assert bad_hdr.status_code == 403

    good_hdr = client.post(
        "/api/auth/create-otp",
        headers={"X-Internal-Secret": "top-secret-bridge-token"},
        json={"email": "SEC1@Example.COM"},
    )
    assert good_hdr.status_code == 200
    otp = good_hdr.json()["otp"]

    # Case-insensitive verify & login
    ver = client.post(
        "/api/auth/verify-otp",
        json={"email": "sec1@example.com", "otp": otp, "password": "StrongPass!2026"},
    )
    assert ver.status_code == 200
    login_ok = client.post(
        "/api/auth/login",
        json={"email": "Sec1@Example.com", "password": "StrongPass!2026"},
    )
    assert login_ok.status_code == 200

    # Rate limiter blocks repeated brute-force login attempts with 429
    reset_rate_limiter()
    statuses = [
        client.post("/api/auth/login", json={"email": "sec1@example.com", "password": "WrongPass!1"}).status_code
        for _ in range(12)
    ]
    assert 429 in statuses
