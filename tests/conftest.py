from datetime import date
from decimal import Decimal

import pytest

from app.integrations.nbu import RateService
from app.services.income import IncomeService
from app.services.payments import PaymentService
from app.storage import Database


class FakeRates:
    """Детерміновані курси для тестів; записує всі звернення."""

    def __init__(self, rates=None, fail=False):
        self.rates = rates or {}
        self.default = Decimal("45.3206")
        self.calls = []
        self.fail = fail

    def __call__(self, day: date, currency: str) -> Decimal:
        from app.integrations.nbu import NbuError

        self.calls.append((day, currency))
        if self.fail:
            raise NbuError("API НБУ недоступний")
        return self.rates.get((day, currency), self.default)


@pytest.fixture
def db():
    database = Database(":memory:")
    database.seed_tax_rules()
    yield database
    database.close()


@pytest.fixture
def fake_rates():
    return FakeRates()


@pytest.fixture
def income(db, fake_rates):
    return IncomeService(db, RateService(db, fake_rates))


@pytest.fixture
def payments(db, income):
    return PaymentService(db, income)
