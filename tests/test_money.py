import pytest
from pydantic import TypeAdapter, ValidationError

from app.money import BIGINT_MAX, Amount, Currency

amount = TypeAdapter(Amount)
currency = TypeAdapter(Currency)


def test_amount_accepts_whole_minor_units():
    assert amount.validate_json("1050") == 1050
    assert amount.validate_json(str(BIGINT_MAX)) == BIGINT_MAX


@pytest.mark.parametrize("raw", ["10.5", "10.0", '"10"', "0", "-5", str(BIGINT_MAX + 1), "true"])
def test_amount_rejects_floats_strings_and_out_of_range(raw):
    with pytest.raises(ValidationError):
        amount.validate_json(raw)


@pytest.mark.parametrize("raw", ['"egp"', '"EG"', '"EGPP"', '"E1P"'])
def test_currency_must_be_three_capital_letters(raw):
    with pytest.raises(ValidationError):
        currency.validate_json(raw)
