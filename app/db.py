import os

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

# Fixed size, no overflow: the API admits at most this many requests at once (app/admission.py), so every
# admitted request is guaranteed a connection.
POOL_SIZE = int(os.environ.get("DB_POOL_SIZE", "20"))

# hide_parameters: a database error's text otherwise includes the values sent (webhook secrets, stored responses),
# and unhandled errors are logged.
engine = create_engine(os.environ["DATABASE_URL"], pool_size=POOL_SIZE, max_overflow=0, hide_parameters=True)
# expire_on_commit=False: objects keep their values after commit, so a response can be built from them
# without reloading each one. Safe because a session lives for one request only.
SessionLocal = sessionmaker(engine, expire_on_commit=False)


def get_session():
    with SessionLocal() as session:
        yield session
