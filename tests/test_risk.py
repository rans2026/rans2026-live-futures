from rans.core.risk import compute_quantity


def test_compute_quantity():
    qty = compute_quantity(equity=100_000, risk_pct=0.01, entry=100, stop=99)
    assert qty == 1000


def test_compute_quantity_invalid_stop():
    qty = compute_quantity(equity=100_000, risk_pct=0.01, entry=99, stop=99)
    assert qty == 0


def test_compute_quantity_short():
    qty = compute_quantity(equity=100_000, risk_pct=0.01, entry=99, stop=100)
    assert qty == 1000
