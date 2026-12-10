import logging
import time
from datetime import datetime, timezone
from uuid import UUID

from sqlalchemy import exists, select

from commercial_platform.config import Settings
from commercial_platform.database import create_session_factory
from commercial_platform.marketing import (
    WhatsAppProviderError,
    create_due_campaign,
    send_marketing_template,
)
from commercial_platform.models import (
    Customer,
    MarketingAutomation,
    MarketingCampaign,
    MarketingCampaignRecipient,
    Tenant,
    TenantStatus,
    utc_now,
)

logger = logging.getLogger("commercial_platform.marketing_worker")


def dispatch_due_campaigns(sessions, settings: Settings) -> int:
    campaign_ids: list[tuple[UUID, UUID]] = []
    with sessions.begin() as session:
        automations = list(
            session.scalars(
                select(MarketingAutomation)
                .join(Tenant, Tenant.id == MarketingAutomation.tenant_id)
                .where(
                    MarketingAutomation.is_active.is_(True),
                    Tenant.status == TenantStatus.ACTIVE,
                    MarketingAutomation.next_run_at.is_not(None),
                    MarketingAutomation.next_run_at <= utc_now(),
                )
                .with_for_update(skip_locked=True)
            ).all()
        )
        for automation in automations:
            campaign = create_due_campaign(session, automation, settings)
            if campaign is not None:
                campaign_ids.append((campaign.id, automation.id))
        pending_campaigns = session.execute(
            select(MarketingCampaign.id, MarketingAutomation.id)
            .join(
                MarketingAutomation,
                MarketingAutomation.tenant_id == MarketingCampaign.tenant_id,
            )
            .join(Tenant, Tenant.id == MarketingCampaign.tenant_id)
            .where(
                MarketingCampaign.status == "sending",
                Tenant.status == TenantStatus.ACTIVE,
                exists(
                    select(MarketingCampaignRecipient.id).where(
                        MarketingCampaignRecipient.campaign_id == MarketingCampaign.id,
                        MarketingCampaignRecipient.status == "pending",
                    )
                ),
            )
        ).all()
        campaign_ids = list(dict.fromkeys([*campaign_ids, *pending_campaigns]))

    for campaign_id, automation_id in campaign_ids:
        with sessions() as session:
            automation = session.get(MarketingAutomation, automation_id)
            campaign = session.get(MarketingCampaign, campaign_id)
            if automation is None or campaign is None:
                continue
            recipient_ids = list(
                session.scalars(
                    select(MarketingCampaignRecipient.id)
                    .where(
                        MarketingCampaignRecipient.campaign_id == campaign_id,
                        MarketingCampaignRecipient.status == "pending",
                    )
                    .order_by(MarketingCampaignRecipient.id)
                ).all()
            )

        for recipient_id in recipient_ids:
            with sessions.begin() as session:
                recipient = session.scalar(
                    select(MarketingCampaignRecipient)
                    .where(MarketingCampaignRecipient.id == recipient_id)
                    .with_for_update(skip_locked=True)
                )
                customer = (
                    session.get(Customer, recipient.customer_id)
                    if recipient is not None
                    else None
                )
                current_automation = session.get(MarketingAutomation, automation_id)
                if (
                    recipient is None
                    or recipient.status != "pending"
                    or customer is None
                    or not customer.marketing_opt_in
                    or customer.phone != recipient.phone
                    or current_automation is None
                    or not current_automation.is_active
                ):
                    if recipient is not None and recipient.status == "pending":
                        recipient.status = "skipped"
                    continue
                recipient.status = "sending"
                customer_name = customer.name
                customer_phone = customer.phone or ""

            with sessions.begin() as session:
                automation = session.get(MarketingAutomation, automation_id)
                campaign = session.get(MarketingCampaign, campaign_id)
                recipient = session.get(MarketingCampaignRecipient, recipient_id)
                if automation is None or campaign is None or recipient is None:
                    continue
                try:
                    message_id = send_marketing_template(
                        automation,
                        campaign,
                        customer_name,
                        customer_phone,
                        settings,
                    )
                except (WhatsAppProviderError, RuntimeError) as error:
                    recipient.status = "failed"
                    recipient.failure_reason = str(error)[:128]
                else:
                    recipient.status = "sent"
                    recipient.provider_message_id = message_id
                    recipient.sent_at = utc_now()

        with sessions.begin() as session:
            campaign = session.get(MarketingCampaign, campaign_id)
            if campaign is None:
                continue
            recipients = list(
                session.scalars(
                    select(MarketingCampaignRecipient).where(
                        MarketingCampaignRecipient.campaign_id == campaign_id
                    )
                ).all()
            )
            campaign.sent_count = sum(item.status == "sent" for item in recipients)
            campaign.failed_count = sum(item.status == "failed" for item in recipients)
            if any(item.status in {"pending", "sending"} for item in recipients):
                campaign.status = "sending"
                campaign.completed_at = None
                continue
            if not recipients or all(item.status == "skipped" for item in recipients):
                campaign.status = "no_recipients"
            elif campaign.failed_count:
                campaign.status = "partial" if campaign.sent_count else "failed"
            else:
                campaign.status = "sent"
            campaign.completed_at = datetime.now(timezone.utc)

    return len(campaign_ids)


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    settings = Settings.from_environment()
    sessions = create_session_factory(settings)
    logger.info("Marketing worker started; it checks for due weekly campaigns.")
    while True:
        dispatch_due_campaigns(sessions, settings)
        time.sleep(60)


if __name__ == "__main__":
    main()
