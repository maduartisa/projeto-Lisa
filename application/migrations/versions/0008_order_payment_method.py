from alembic import op
import sqlalchemy as sa

revision = "0008_order_payment_method"
down_revision = "0007_whatsapp_marketing"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("orders") as batch_op:
        batch_op.add_column(sa.Column("payment_method", sa.String(length=16)))
        batch_op.create_check_constraint(
            "ck_orders_payment_method",
            "payment_method IS NULL OR payment_method IN ('pix', 'card', 'cash')",
        )


def downgrade() -> None:
    with op.batch_alter_table("orders") as batch_op:
        batch_op.drop_constraint("ck_orders_payment_method", type_="check")
        batch_op.drop_column("payment_method")
