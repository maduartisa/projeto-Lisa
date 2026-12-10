import hashlib
import hmac
import json
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import select

from commercial_platform.marketing import next_campaign_run
from commercial_platform.models import (
    MarketingAutomation,
    MarketingCampaign,
    MarketingCampaignRecipient,
)
from commercial_platform.marketing_worker import dispatch_due_campaigns

from conftest import login


def headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def create_product(client, auth_headers):
    response = client.post(
        "/api/v1/admin/products",
        headers=auth_headers,
        json={
            "sku": "WEEKLY-001",
            "name": "Produto da semana",
            "category": "Acessórios",
            "price": "39.90",
            "stock_quantity": "5",
        },
    )
    assert response.status_code == 201
    return response.json()


def create_customer(client, auth_headers, *, opt_in: bool, phone: str = "11999999999"):
    response = client.post(
        "/api/v1/admin/customers",
        headers=auth_headers,
        json={
            "name": "Cliente de teste",
            "phone": phone,
            "marketing_opt_in": opt_in,
        },
    )
    assert response.status_code == 201
    return response.json()


def configure_meta(client, auth_headers, phone_number_id="1234567890"):
    return client.post(
        "/api/v1/admin/marketing/settings",
        headers=auth_headers,
        json={
            "meta_phone_number_id": phone_number_id,
            "meta_access_token": "test-token-with-more-than-twenty-characters",
            "meta_template_name": "weekly_catalog_promo",
            "meta_template_language": "pt_BR",
        },
    )


def test_marketing_preview_requires_opt_in_and_meta_token_is_never_returned(client):
    admin = headers(login(client, "empresa-a"))
    create_product(client, admin)
    create_customer(client, admin, opt_in=True)
    create_customer(client, admin, opt_in=False, phone="11988888888")

    configured = configure_meta(client, admin)
    assert configured.status_code == 200
    assert "test-token-with-more-than-twenty-characters" not in configured.text

    settings_response = client.get(
        "/api/v1/admin/marketing/settings", headers=admin
    )
    assert settings_response.status_code == 200
    assert settings_response.json()["opted_in_customer_count"] == 1
    assert "meta_access_token" not in settings_response.text
    activated = client.post(
        "/api/v1/admin/marketing/automation",
        headers=admin,
        json={"active": True},
    )
    assert activated.status_code == 200
    assert activated.json()["active"] is True
    assert activated.json()["next_run_at"] is not None

    preview = client.get("/api/v1/admin/marketing/preview", headers=admin)
    assert preview.status_code == 200
    assert preview.json()["product_name"] == "Produto da semana"
    assert preview.json()["eligible_customer_count"] == 1

    other_company = headers(login(client, "empresa-b"))
    assert configure_meta(client, other_company).status_code == 409
    assert configure_meta(client, other_company, phone_number_id="9988776655").status_code == 200
    other_preview = client.get(
        "/api/v1/admin/marketing/preview", headers=other_company
    )
    assert other_preview.status_code == 409


def test_weekly_schedule_uses_brasilia_time_and_skips_nonconsenting_customers(
    client, monkeypatch
):
    scheduled = next_campaign_run(
        datetime(2026, 12, 9, 14, tzinfo=timezone.utc)
    )
    assert scheduled == datetime(2026, 12, 16, 13, tzinfo=timezone.utc)
    assert scheduled.astimezone(ZoneInfo("America/Sao_Paulo")).hour == 10

    admin = headers(login(client, "empresa-a"))
    product = create_product(client, admin)
    opted_in = create_customer(client, admin, opt_in=True)
    create_customer(client, admin, opt_in=False, phone="11988888888")
    assert configure_meta(client, admin).status_code == 200

    session_factory = client.app.state.session_factory
    with session_factory.begin() as session:
        automation = session.scalar(
            select(MarketingAutomation).where(
                MarketingAutomation.meta_phone_number_id == "1234567890"
            )
        )
        automation.is_active = True
        automation.next_run_at = datetime.now(timezone.utc) - timedelta(minutes=1)

    delivered = []

    def fake_send(automation, campaign, customer_name, customer_phone, settings):
        delivered.append((customer_name, customer_phone, campaign.product_id))
        return "wamid.test-message"

    monkeypatch.setattr(
        "commercial_platform.marketing_worker.send_marketing_template", fake_send
    )
    assert dispatch_due_campaigns(
        session_factory, client.app.state.settings
    ) == 1
    assert len(delivered) == 1
    assert str(delivered[0][2]) == product["id"]

    with session_factory() as session:
        campaign = session.scalar(select(MarketingCampaign))
        recipients = list(session.scalars(select(MarketingCampaignRecipient)).all())
        assert campaign.status == "sent"
        assert campaign.sent_count == 1
        assert [str(item.customer_id) for item in recipients] == [opted_in["id"]]


def test_meta_signed_sair_message_revokes_marketing_consent(client):
    admin = headers(login(client, "empresa-a"))
    create_customer(client, admin, opt_in=True)
    assert configure_meta(client, admin).status_code == 200
    body = json.dumps(
        {
            "entry": [
                {
                    "changes": [
                        {
                            "value": {
                                "metadata": {"phone_number_id": "1234567890"},
                                "messages": [
                                    {
                                        "from": "5511999999999",
                                        "text": {"body": "SAIR"},
                                    }
                                ],
                            }
                        }
                    ]
                }
            ]
        }
    ).encode()
    app_secret = client.app.state.settings.whatsapp_meta_app_secret
    signature = "sha256=" + hmac.new(
        app_secret.encode(), body, hashlib.sha256
    ).hexdigest()

    response = client.post(
        "/api/v1/webhooks/whatsapp",
        content=body,
        headers={"x-hub-signature-256": signature},
    )
    assert response.status_code == 200
    assert response.json()["opt_outs_recorded"] == 1

    customer = client.get("/api/v1/admin/customers", headers=admin).json()[0]
    assert customer["marketing_opt_in"] is False
    assert customer["marketing_opt_out_at"] is not None

    rejected = client.post(
        "/api/v1/webhooks/whatsapp",
        content=body,
        headers={"x-hub-signature-256": "sha256=invalid"},
    )
    assert rejected.status_code == 401
