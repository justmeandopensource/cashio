"""Add audit_log, filled by a trigger on every table with the user's data.

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-29

One new table, one function and 16 triggers (see app/database/audit.py for
what they record). No existing row changes.

A revision that adds a table or a secret column creates (or drops and
creates) the trigger for it; one that changes the function replaces it with
its own full copy.

Never edit this file.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None

# INSERT keeps the whole new row, DELETE the whole old row, UPDATE the changed
# columns of both. The arguments are the primary key column, the columns to
# redact, and the columns whose change alone is not worth an entry.
#
# The app describes the request in transaction-local settings. A pooled
# connection gives '' instead of NULL for one that an earlier transaction set,
# hence the nullif. Direct SQL has none.
AUDIT_FUNCTION = """
CREATE FUNCTION public.cashio_audit() RETURNS trigger LANGUAGE plpgsql AS $audit$
DECLARE
    secret text[] := string_to_array(TG_ARGV[1], ',');
    quiet text[] := string_to_array(TG_ARGV[2], ',');
    old_row jsonb;
    new_row jsonb;
    row_id bigint;
    changed text[];
    name text;
BEGIN
    IF TG_OP <> 'INSERT' THEN old_row := to_jsonb(OLD); END IF;
    IF TG_OP <> 'DELETE' THEN new_row := to_jsonb(NEW); END IF;
    row_id := COALESCE(new_row, old_row) ->> TG_ARGV[0];

    IF TG_OP = 'UPDATE' THEN
        SELECT array_agg(n.key) INTO changed
        FROM jsonb_each(new_row) n WHERE n.value IS DISTINCT FROM old_row -> n.key;
        IF changed IS NULL OR changed <@ quiet THEN RETURN NULL; END IF;
        SELECT jsonb_object_agg(c, old_row -> c), jsonb_object_agg(c, new_row -> c)
        INTO old_row, new_row FROM unnest(changed) c;
    END IF;

    FOREACH name IN ARRAY secret LOOP
        IF old_row ? name THEN old_row := old_row || jsonb_build_object(name, '[redacted]'); END IF;
        IF new_row ? name THEN new_row := new_row || jsonb_build_object(name, '[redacted]'); END IF;
    END LOOP;

    INSERT INTO public.audit_log (txid, request_id, actor, user_id, api_token_id, ledger_id,
                                  operation, table_name, row_pk, action, before, after)
    VALUES (pg_current_xact_id()::text::bigint,
            nullif(current_setting('cashio.request_id', true), '')::uuid,
            nullif(current_setting('cashio.actor', true), ''),
            nullif(current_setting('cashio.user_id', true), '')::integer,
            nullif(current_setting('cashio.api_token_id', true), '')::integer,
            nullif(current_setting('cashio.ledger_id', true), '')::integer,
            nullif(current_setting('cashio.operation', true), ''),
            TG_TABLE_NAME, row_id, lower(TG_OP), old_row, new_row);
    RETURN NULL;
END $audit$
"""

# table: (primary key, columns to redact, columns not worth an entry)
AUDITED = {
    "users": ("user_id", "hashed_password", ""),
    "api_tokens": ("id", "token_hash", "last_used_at"),
    "ledgers": ("ledger_id", "", ""),
    "accounts": ("account_id", "", ""),
    "categories": ("category_id", "", ""),
    "transactions": ("transaction_id", "", ""),
    "transaction_splits": ("split_id", "", ""),
    "tags": ("tag_id", "", ""),
    "transaction_tags": ("id", "", ""),
    "asset_types": ("asset_type_id", "", ""),
    "physical_assets": ("physical_asset_id", "", ""),
    "asset_transactions": ("asset_transaction_id", "", ""),
    "amcs": ("amc_id", "", ""),
    # The nightly job writes these for every fund.
    "mutual_funds": ("mutual_fund_id", "", "latest_nav,last_nav_update,current_value,updated_at"),
    "mf_transactions": ("mf_transaction_id", "", ""),
    "budgets": ("budget_id", "", ""),
}


def upgrade() -> None:
    op.create_table(
        "audit_log",
        sa.Column("audit_id", sa.Integer(), nullable=False),
        sa.Column("at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("txid", sa.BigInteger(), nullable=False),
        sa.Column("request_id", sa.UUID(), nullable=True),
        sa.Column("actor", sa.String(20), nullable=True),
        sa.Column("user_id", sa.Integer(), nullable=True),
        sa.Column("api_token_id", sa.Integer(), nullable=True),
        sa.Column("ledger_id", sa.Integer(), nullable=True),
        sa.Column("operation", sa.String(200), nullable=True),
        sa.Column("table_name", sa.String(63), nullable=False),
        sa.Column("row_pk", sa.BigInteger(), nullable=False),
        # text: a CHECK ... IN on a varchar reads differently after a dump and reload
        sa.Column("action", sa.Text(), nullable=False),
        sa.Column("before", postgresql.JSONB(), nullable=True),
        sa.Column("after", postgresql.JSONB(), nullable=True),
        sa.PrimaryKeyConstraint("audit_id", name="audit_log_pkey"),
        sa.CheckConstraint("action IN ('insert', 'update', 'delete')", name="audit_log_action_check"),
    )
    op.create_index("idx_audit_log_request_id", "audit_log", ["request_id"])
    op.create_index("idx_audit_log_row", "audit_log", ["table_name", "row_pk"])
    op.execute(AUDIT_FUNCTION)
    for table, (pk, secret, quiet) in AUDITED.items():
        op.execute(
            f"CREATE TRIGGER cashio_audit AFTER INSERT OR UPDATE OR DELETE ON public.{table} "
            f"FOR EACH ROW EXECUTE FUNCTION public.cashio_audit('{pk}', '{secret}', '{quiet}')"
        )


def downgrade() -> None:
    # Cashio has no downgrades: roll back with a backup restore, or fix forward.
    raise NotImplementedError("Cashio migrations are not reversible; restore a backup instead.")
