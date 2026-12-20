"""no overdraft and append-only postings

Revision ID: 90a1ed6c3883
Revises: d191b473a6ae
Create Date: 2026-12-20 17:46:01.284005
"""

from alembic import op

revision = '90a1ed6c3883'
down_revision = 'd191b473a6ae'
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Hand-written: autogenerate detects neither CHECK constraints added to an existing table nor triggers.

    # Accounts that may not go negative can't, whatever code (or person) writes to them.
    op.create_check_constraint(
        op.f("ck_accounts_no_overdraft"), "accounts", "allow_negative OR available >= 0"
    )

    # Postings are history: never edited, never deleted. A mistake is fixed with a new reversal entry.
    # BEFORE ... FOR EACH ROW fires before the change happens, so it's refused at the statement, not at commit.
    # TRUNCATE is not covered: it's an admin operation (the test suite uses it to clean up).
    op.execute("""
        CREATE FUNCTION reject_posting_change() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'postings are append-only: % is not allowed, write a reversal entry', TG_OP
                USING ERRCODE = 'restrict_violation';
        END
        $$;
    """)
    op.execute("""
        CREATE TRIGGER postings_append_only
        BEFORE UPDATE OR DELETE ON postings
        FOR EACH ROW EXECUTE FUNCTION reject_posting_change();
    """)


def downgrade() -> None:
    op.execute("DROP TRIGGER postings_append_only ON postings")
    op.execute("DROP FUNCTION reject_posting_change()")
    op.drop_constraint(op.f("ck_accounts_no_overdraft"), "accounts", type_="check")
