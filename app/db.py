import os

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

engine = create_engine(os.environ["DATABASE_URL"])
# expire_on_commit=False: objects keep their values after commit, so a response can be built from them
# without reloading each one. Safe because a session lives for one request only.
SessionLocal = sessionmaker(engine, expire_on_commit=False)


def get_session():
    with SessionLocal() as session:
        yield session
