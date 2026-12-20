"""Create a merchant and print its API key (shown once, never stored).

    docker compose run --rm api python -m app.create_merchant "My shop"
"""

import sys

from app.db import SessionLocal
from app.merchants import create_merchant

if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit('usage: python -m app.create_merchant "Merchant name"')
    with SessionLocal() as session:
        merchant, key = create_merchant(session, sys.argv[1])
        session.commit()
        print(f"merchant id: {merchant.id}")
        print(f"API key:     {key}")
        print("Save the key now: it can't be shown again.")
