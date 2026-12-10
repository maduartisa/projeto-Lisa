import json
import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen
from uuid import UUID
from zoneinfo import ZoneInfo

from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from commercial_platform.config import Settings
from commercial_platform.models import (
    Customer,
    MarketingAutomation,
    MarketingCampaign,
    MarketingCampaignRecipient,
    Order,
    OrderItem,
    OrderStatus,
    Product,
    Tenant,
    utc_now,
)

BRASILIA = ZoneInfo("America/Sao_Paulo")
CAMPAIGN_WEEKDAY = 2
CAMPAIGN_HOUR = 10


class WhatsAppProviderError(RuntimeError):
    pass


def _cipher(settings: Settings) -> Fernet:
    if not settings.marketing_encryption_key:
        raise RuntimeError("MARKETING_ENCRYPTION_KEY não está configurada.")
    try:
        return Fernet(settings.marketing_encryption_key.encode("ascii"))
    except (ValueError, UnicodeEncodeError):
        raise RuntimeError("MARKETING_ENCRYPTION_KEY não é uma chave Fernet válida.") from None


def encrypt_access_token(token: str, settings: Settings) -> str:
    return _cipher(settings).encrypt(token.encode("utf-8")).decode("ascii")


def decrypt_access_token(encrypted_token: str, settings: Settings) -> str:
    try:
        return _cipher(settings).decrypt(encrypted_token.encode("ascii")).decode("utf-8")
    except (InvalidToken, UnicodeEncodeError, UnicodeDecodeError):
        raise RuntimeError("Não foi possível descriptografar a credencial Meta.") from None


def next_campaign_run(
    now: datetime | None = None,
    *,
    weekday: int = CAMPAIGN_WEEKDAY,
    hour: int = CAMPAIGN_HOUR,
) -> datetime:
    current = (now or utc_now()).astimezone(BRASILIA)
    days_until = (weekday - current.weekday()) % 7
    candidate = (current + timedelta(days=days_until)).replace(
        hour=hour, minute=0, second=0, microsecond=0
    )
    if candidate <= current:
        candidate += timedelta(days=7)
    return candidate.astimezone(timezone.utc)


def recommend_product(session: Session, tenant_id: UUID) -> Product | None:
    products = list(
        session.scalars(
            select(Product).where(
                Product.tenant_id == tenant_id,
                Product.is_active.is_(True),
                Product.stock_quantity > 0,
            )
        ).all()
    )
    if not products:
        return None

    since = utc_now() - timedelta(days=90)
    sales = session.execute(
        select(OrderItem.product_id, func.sum(OrderItem.quantity))
        .join(Order, Order.id == OrderItem.order_id)
        .where(
            Order.tenant_id == tenant_id,
            Order.status == OrderStatus.COMPLETED,
            Order.created_at >= since,
        )
        .group_by(OrderItem.product_id)
    ).all()
    units_sold = {product_id: Decimal(quantity) for product_id, quantity in sales}
    available_ids = {product.id for product in products}
    units_sold = {
        product_id: quantity
        for product_id, quantity in units_sold.items()
        if product_id in available_ids
    }

    if units_sold:
        category_sales: dict[str, Decimal] = {}
        product_by_id = {product.id: product for product in products}
        for product_id, quantity in units_sold.items():
            category = product_by_id[product_id].category
            category_sales[category] = category_sales.get(category, Decimal("0")) + quantity
        preferred_category = max(category_sales, key=category_sales.get)
        candidates = [
            product for product in products if product.category == preferred_category
        ]
        return max(
            candidates,
            key=lambda product: (
                units_sold.get(product.id, Decimal("0")),
                product.stock_quantity,
                product.name,
            ),
        )

    return max(
        products,
        key=lambda product: (product.stock_quantity, product.created_at, product.name),
    )


def eligible_customers(session: Session, tenant_id: UUID) -> list[Customer]:
    candidates = list(
        session.scalars(
            select(Customer)
            .where(
                Customer.tenant_id == tenant_id,
                Customer.marketing_opt_in.is_(True),
                Customer.phone.is_not(None),
            )
            .order_by(Customer.id)
        ).all()
    )
    return [
        customer
        for customer in candidates
        if normalize_whatsapp_phone(customer.phone or "") is not None
    ]


def normalize_whatsapp_phone(phone: str) -> str | None:
    number = re.sub(r"[^0-9]", "", phone)
    if len(number) in {10, 11}:
        number = f"55{number}"
    if not 12 <= len(number) <= 15:
        return None
    return number


def send_marketing_template(
    automation: MarketingAutomation,
    campaign: MarketingCampaign,
    customer_name: str,
    customer_phone: str,
    settings: Settings,
) -> str:
    phone = normalize_whatsapp_phone(customer_phone)
    if phone is None:
        raise WhatsAppProviderError("invalid_phone")

    token = decrypt_access_token(automation.meta_access_token_encrypted, settings)
    price = f"R$ {campaign.product_price:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    parameters = [
        customer_name[:60],
        campaign.product_name[:160],
        price[:32],
        campaign.product_category[:100],
        campaign.catalog_url[:256],
    ]
    payload = {
        "messaging_product": "whatsapp",
        "to": phone,
        "type": "template",
        "template": {
            "name": automation.meta_template_name,
            "language": {"code": automation.meta_template_language},
            "components": [
                {
                    "type": "body",
                    "parameters": [
                        {"type": "text", "text": value} for value in parameters
                    ],
                }
            ],
        },
    }
    request = Request(
        (
            f"https://graph.facebook.com/{settings.whatsapp_graph_api_version}/"
            f"{automation.meta_phone_number_id}/messages"
        ),
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urlopen(request, timeout=15) as response:
            result = json.loads(response.read().decode("utf-8"))
    except HTTPError as error:
        raise WhatsAppProviderError(f"meta_http_{error.code}") from None
    except (URLError, TimeoutError, OSError):
        raise WhatsAppProviderError("meta_network_error") from None
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise WhatsAppProviderError("meta_invalid_response") from None

    messages = result.get("messages")
    if not isinstance(messages, list) or not messages or not isinstance(messages[0], dict):
        raise WhatsAppProviderError("meta_missing_message_id")
    message_id = messages[0].get("id")
    if not isinstance(message_id, str) or not message_id:
        raise WhatsAppProviderError("meta_missing_message_id")
    return message_id[:256]


def create_due_campaign(
    session: Session, automation: MarketingAutomation, settings: Settings
) -> MarketingCampaign | None:
    product = recommend_product(session, automation.tenant_id)
    tenant = session.get(Tenant, automation.tenant_id)
    if product is None or tenant is None:
        automation.next_run_at = next_campaign_run(
            weekday=automation.weekday, hour=automation.send_hour
        )
        automation.last_run_at = utc_now()
        return None
    base_url = urlsplit(settings.public_base_url or "")
    if base_url.scheme != "https" or not base_url.netloc:
        raise RuntimeError("PUBLIC_BASE_URL precisa ser uma URL HTTPS pública.")
    customers = eligible_customers(session, automation.tenant_id)
    now = utc_now()
    campaign = MarketingCampaign(
        tenant_id=automation.tenant_id,
        product_id=product.id,
        product_name=product.name,
        product_category=product.category,
        product_price=product.price,
        catalog_url=f"{settings.public_base_url.rstrip('/')}/catalog/{tenant.slug}",
        status="sending",
        recipient_count=len(customers),
        scheduled_for=automation.next_run_at or now,
    )
    session.add(campaign)
    session.flush()
    campaign_id = campaign.id
    session.add_all(
        MarketingCampaignRecipient(
            tenant_id=automation.tenant_id,
            campaign_id=campaign.id,
            customer_id=customer.id,
            phone=customer.phone or "",
        )
        for customer in customers
    )
    automation.last_run_at = now
    automation.next_run_at = next_campaign_run(now, weekday=automation.weekday, hour=automation.send_hour)
    return session.get(MarketingCampaign, campaign_id)
