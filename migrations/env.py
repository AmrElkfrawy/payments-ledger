import os

from alembic import context
from sqlalchemy import create_engine

from app.models import Base

# shortcut: online mode only (no `alembic upgrade --sql`); add offline mode if we ever need SQL scripts for a DBA.
# Autogenerate compares Base.metadata with the database. It does not see triggers: add those by hand.
engine = create_engine(os.environ["DATABASE_URL"])
with engine.connect() as connection:
    context.configure(connection=connection, target_metadata=Base.metadata)
    with context.begin_transaction():
        context.run_migrations()
