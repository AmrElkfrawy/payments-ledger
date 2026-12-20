from typing import Annotated

from fastapi import Depends, FastAPI, Path
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.db import get_session
from app.errors import ApiError, install_error_handlers
from app.ledger import transfer
from app.merchants import current_merchant
from app.models import Account, Merchant
from app.money import BIGINT_MAX
from app.schemas import AccountCreate, AccountOut, TransferCreate, TransferOut

app = FastAPI(title="Ledger")
install_error_handlers(app)

DbSession = Annotated[Session, Depends(get_session)]
CurrentMerchant = Annotated[Merchant, Depends(current_merchant)]
PathId = Annotated[int, Path(gt=0, le=BIGINT_MAX)]  # larger ids would overflow BIGINT and become a 500


@app.get("/health")
def health(session: DbSession):
    session.execute(text("SELECT 1"))
    return {"status": "ok"}


@app.post("/accounts", status_code=201, response_model=AccountOut)
def create_account(body: AccountCreate, merchant: CurrentMerchant, session: DbSession):
    account = Account(merchant_id=merchant.id, **body.model_dump())
    session.add(account)
    session.commit()  # INSERT ... RETURNING already loaded balance, available and created_at
    return account


@app.get("/accounts/{account_id}", response_model=AccountOut)
def get_account(account_id: PathId, merchant: CurrentMerchant, session: DbSession):
    account = session.scalar(select(Account).where(Account.id == account_id, Account.merchant_id == merchant.id))
    if account is None:  # another merchant's account gets the same answer as a missing one
        raise ApiError(404, "account_not_found", "Account not found")
    return account


@app.post("/transfers", status_code=201, response_model=TransferOut)
def create_transfer(body: TransferCreate, merchant: CurrentMerchant, session: DbSession):
    entry_id = transfer(session, merchant.id, body.from_account_id, body.to_account_id, body.amount, body.currency,
                        body.description)
    session.commit()  # on any error above, the session closes without commit: everything rolls back
    return TransferOut(id=entry_id, **body.model_dump())
