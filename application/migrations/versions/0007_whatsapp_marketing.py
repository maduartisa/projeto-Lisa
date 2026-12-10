from alembic import op
import sqlalchemy as sa

revision = "0007_whatsapp_marketing"
down_revision = "0006_purchase_nfe"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "customers",
        sa.Column("marketing_opt_in", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.add_column("customers", sa.Column("marketing_opt_in_at", sa.DateTime(timezone=True)))
    op.add_column("customers", sa.Column("marketing_opt_out_at", sa.DateTime(timezone=True)))
    op.create_table(
        "marketing_automations",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("meta_phone_number_id", sa.String(length=32), nullable=False),
        sa.Column("meta_access_token_encrypted", sa.Text(), nullable=False),
        sa.Column("meta_template_name", sa.String(length=128), nullable=False),
        sa.Column("meta_template_language", sa.String(length=16), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False),
        sa.Column("weekday", sa.Integer(), nullable=False),
        sa.Column("send_hour", sa.Integer(), nullable=False),
        sa.Column("next_run_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_run_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("weekday BETWEEN 0 AND 6", name="ck_marketing_weekday"),
        sa.CheckConstraint("send_hour BETWEEN 0 AND 23", name="ck_marketing_send_hour"),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "meta_phone_number_id", name="uq_marketing_meta_phone_number"
        ),
        sa.UniqueConstraint("tenant_id", name="uq_marketing_automations_tenant"),
    )
    op.create_table(
        "marketing_campaigns",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("product_id", sa.Uuid(), nullable=False),
        sa.Column("product_name", sa.String(length=160), nullable=False),
        sa.Column("product_category", sa.String(length=100), nullable=False),
        sa.Column("product_price", sa.Numeric(12, 2), nullable=False),
        sa.Column("catalog_url", sa.String(length=512), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("recipient_count", sa.Integer(), nullable=False),
        sa.Column("sent_count", sa.Integer(), nullable=False),
        sa.Column("failed_count", sa.Integer(), nullable=False),
        sa.Column("scheduled_for", sa.DateTime(timezone=True), nullable=False),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "status IN ('sending', 'sent', 'partial', 'failed', 'no_recipients')",
            name="ck_marketing_campaign_status",
        ),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("tenant_id", "id", name="uq_marketing_campaigns_tenant_id"),
    )
    op.create_index(
        "ix_marketing_campaigns_tenant_created",
        "marketing_campaigns",
        ["tenant_id", "created_at"],
    )
    op.create_table(
        "marketing_campaign_recipients",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("campaign_id", sa.Uuid(), nullable=False),
        sa.Column("customer_id", sa.Uuid(), nullable=False),
        sa.Column("phone", sa.String(length=32), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("provider_message_id", sa.String(length=256), nullable=True),
        sa.Column("failure_reason", sa.String(length=128), nullable=True),
        sa.Column("sent_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "status IN ('pending', 'sending', 'sent', 'failed', 'skipped')",
            name="ck_marketing_recipient_status",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "campaign_id"],
            ["marketing_campaigns.tenant_id", "marketing_campaigns.id"],
            ondelete="CASCADE",
            name="fk_marketing_recipient_campaign_tenant",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "customer_id"],
            ["customers.tenant_id", "customers.id"],
            ondelete="RESTRICT",
            name="fk_marketing_recipient_customer_tenant",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("campaign_id", "customer_id", name="uq_marketing_recipient"),
    )
    op.create_index(
        "ix_marketing_recipients_campaign_status",
        "marketing_campaign_recipients",
        ["campaign_id", "status"],
    )


def downgrade() -> None:
    op.drop_index("ix_marketing_recipients_campaign_status", table_name="marketing_campaign_recipients")
    op.drop_table("marketing_campaign_recipients")
    op.drop_index("ix_marketing_campaigns_tenant_created", table_name="marketing_campaigns")
    op.drop_table("marketing_campaigns")
    op.drop_table("marketing_automations")
    op.drop_column("customers", "marketing_opt_out_at")
    op.drop_column("customers", "marketing_opt_in_at")
    op.drop_column("customers", "marketing_opt_in")
