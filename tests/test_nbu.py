from datetime import date
from decimal import Decimal

import pytest
import requests

from app.integrations.nbu import NbuError, RateService, get_nbu_rate


class FakeResponse:
    def __init__(self, payload=None, status=200, text=None):
        self.payload = payload
        self.status = status
        self.text = text

    def raise_for_status(self):
        if self.status >= 400:
            raise requests.HTTPError(f"{self.status}")

    def json(self, **kwargs):
        if self.text is not None:
            import json
            return json.loads(self.text, **kwargs)
        return self.payload


class FakeSession:
    def __init__(self, response=None, exc=None):
        self.response = response
        self.exc = exc
        self.requests = []

    def get(self, url, params=None, timeout=None):
        self.requests.append((url, params, timeout))
        if self.exc:
            raise self.exc
        return self.response


DAY = date(2026, 11, 9)


def test_success_uses_decimal_and_params():
    s = FakeSession(FakeResponse(text='[{"r030":840,"txt":"Долар США","rate":45.3206,"cc":"USD",'
                                      '"exchangedate":"09.11.2026"}]'))
    rate = get_nbu_rate(DAY, "usd", session=s)
    assert rate == Decimal("45.3206")
    assert isinstance(rate, Decimal)
    _, params, timeout = s.requests[0]
    assert params == {"valcode": "USD", "date": "20261109", "json": ""}
    assert timeout == 10


@pytest.mark.parametrize("payload", [
    [],
    {"error": "x"},
    [{"cc": "EUR", "rate": "50", "exchangedate": "09.11.2026"}],
    [{"cc": "USD", "rate": "45", "exchangedate": "08.11.2026"}],  # інша дата — не підставляємо
    [{"cc": "USD", "rate": "0", "exchangedate": "09.11.2026"}],
    [{"cc": "USD", "exchangedate": "09.11.2026"}],
])
def test_invalid_responses(payload):
    with pytest.raises(NbuError):
        get_nbu_rate(DAY, "USD", session=FakeSession(FakeResponse(payload)))


def test_http_error_and_network_error():
    with pytest.raises(NbuError):
        get_nbu_rate(DAY, session=FakeSession(FakeResponse([], status=503)))
    with pytest.raises(NbuError):
        get_nbu_rate(DAY, session=FakeSession(exc=requests.ConnectionError("down")))
    with pytest.raises(NbuError):
        get_nbu_rate(DAY, session=FakeSession(FakeResponse(text="<html>")))


def test_rate_service_caches(db, fake_rates):
    svc = RateService(db, fake_rates)
    assert svc.get(DAY) == (Decimal("45.3206"), "nbu")
    assert svc.get(DAY) == (Decimal("45.3206"), "nbu")
    assert len(fake_rates.calls) == 1
    svc.get(DAY, refresh=True)
    assert len(fake_rates.calls) == 2


def test_rate_service_manual_and_failure(db, fake_rates):
    fake_rates.fail = True
    svc = RateService(db, fake_rates)
    with pytest.raises(NbuError):
        svc.get(DAY)
    svc.set_manual(DAY, "USD", "41,5")
    assert svc.get(DAY) == (Decimal("41.5"), "manual")
    with pytest.raises(ValueError):
        svc.set_manual(DAY, "USD", "0")


def test_manual_rate_does_not_override_official(db, fake_rates):
    svc = RateService(db, fake_rates)
    svc.get(DAY)
    assert svc.set_manual(DAY, "USD", "45.3206") == Decimal("45.3206")
    assert svc.get(DAY) == (Decimal("45.3206"), "nbu")
    with pytest.raises(ValueError, match="офіційний курс"):
        svc.set_manual(DAY, "USD", "40")
