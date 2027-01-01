from datetime import datetime, timedelta, timezone
from decimal import Decimal
import pytest

from glassledger.domain.models import OrderIntent, OrderSide
from glassledger.engine.broker import PaperBroker
from glassledger.engine.portfolio import PortfolioManager, compute_xirr
from glassledger.storage.postgres import PostgresStorage


def test_compute_xirr_math():
    """Proves XIRR computes correct annualized return on standard irregular cash flows."""
    d0 = datetime(2025, 1, 1, 10, 0, tzinfo=timezone.utc)
    d1 = d0 + timedelta(days=180)
    d2 = d0 + timedelta(days=365)

    # Deposit 10,000 on day 0, deposit 5,000 on day 180, terminal value 18,000 on day 365
    cfs = [
        (d0, -10000.0),
        (d1, -5000.0),
        (d2, 18000.0),
    ]
    rate = compute_xirr(cfs)
    # Expected return is roughly 22-25% annualized
    assert 15.0 < rate < 30.0


def test_compute_xirr_zero_cashflows():
    """Proves XIRR handles edge cases gracefully."""
    assert compute_xirr([]) == 0.0
    d0 = datetime.now(timezone.utc)
    assert compute_xirr([(d0, 100.0)]) == 0.0
    assert compute_xirr([(d0, -100.0), (d0, -200.0)]) == 0.0


def test_portfolio_valuation_and_unit_accounting():
    """
    Proves Virtual Wallet computes NAV, Number of Units, and holdings accurately.
    """
    pg = PostgresStorage()
    pm = PortfolioManager(pg=pg)
    summary = pm.get_portfolio_summary(1)

    p = summary["portfolio"]
    assert "total_net_assets" in p
    assert "nav_per_unit" in p
    assert "no_of_units" in p
    assert "xirr" in p
    assert "available_cash" in p
    assert Decimal(p["no_of_units"]) == Decimal("10000.00")

    # Total Net Assets = Wallet Balance + Securities Value
    net_assets = Decimal(p["total_net_assets"])
    wallet_bal = Decimal(p["wallet_balance"])
    sec_val = Decimal(p["securities_market_value"])
    assert net_assets == wallet_bal + sec_val


def test_virtual_trade_execution_updates_wallet():
    """
    Proves executing a virtual trade updates portfolio holdings, available cash,
    and recalculates NAV without actual payments.
    """
    pg = PostgresStorage()
    pm = PortfolioManager(pg=pg)
    initial_summary = pm.get_portfolio_summary(1)
    initial_cash = Decimal(initial_summary["portfolio"]["wallet_balance"])

    # Place a virtual BUY trade for 5 RELIANCE at 2850.0000
    import uuid
    uid = uuid.uuid4().hex[:8]
    order_id = f"ord_virt_trade_{uid}"
    fill_id = f"fill_virt_trade_{uid}"
    order = OrderIntent(
        order_id=order_id,
        investor_id=1,
        symbol="RELIANCE",
        side=OrderSide.BUY,
        quantity=5,
        price=Decimal("2850.0000"),
        reserved_amount=Decimal("15000.0000"),
        decision_ref="dec_virt_01",
    )

    broker = PaperBroker()
    fill = broker.submit_order(order)

    with pg.get_connection_context() as conn:
        pg.submit_order_intent(conn, order)
        fill_payload = {
            "fill_id": fill_id,
            "order_id": order_id,
            "quantity": fill.quantity,
            "price": str(fill.price),
            "fee": str(fill.fee),
            "fee_breakdown": fill.fee_breakdown,
        }
        res = pg.process_fill(conn, fill_payload)
        assert res == "APPLIED"

    updated_summary = pm.get_portfolio_summary(1)
    updated_cash = Decimal(updated_summary["portfolio"]["wallet_balance"])

    # Wallet balance must have decreased by total cost (shares + statutory fees)
    assert updated_cash < initial_cash
    assert Decimal(updated_summary["portfolio"]["securities_market_value"]) > Decimal("0.00")

    # RELIANCE must be in holdings
    symbols_held = [h["symbol"] for h in updated_summary["holdings"]]
    assert "RELIANCE" in symbols_held


def test_wallet_summary_refreshes_live_quotes_for_unrealized_pnl(monkeypatch):
    """
    Proves GET /api/wallet/summary fetches latest market quotes for held symbols,
    updates stocks.current_price, and computes unrealized gain/loss relative to avg_buy_price.
    """
    import io
    import json
    import uuid
    from glassledger.web import server

    pg = PostgresStorage()
    symbol = "INFY"
    uid = uuid.uuid4().hex[:8]
    order_id = f"ord_mtm_{uid}"
    fill_id = f"fill_mtm_{uid}"
    buy_price = Decimal("1500.0000")
    live_price = Decimal("1620.0000")

    order = OrderIntent(
        order_id=order_id,
        investor_id=1,
        symbol=symbol,
        side=OrderSide.BUY,
        quantity=10,
        price=buy_price,
        reserved_amount=Decimal("20000.0000"),
        decision_ref=f"dec_mtm_{uid}",
    )
    fill = PaperBroker().submit_order(order)
    with pg.get_connection_context() as conn:
        pg.submit_order_intent(conn, order)
        res = pg.process_fill(
            conn,
            {
                "fill_id": fill_id,
                "order_id": order_id,
                "quantity": fill.quantity,
                "price": str(fill.price),
                "fee": str(fill.fee),
                "fee_breakdown": fill.fee_breakdown,
            },
        )
        assert res == "APPLIED"
    pg.update_stock_price(symbol, buy_price)

    class _FakeResp:
        def __init__(self, payload: dict):
            self._buf = io.BytesIO(json.dumps(payload).encode())

        def read(self):
            return self._buf.read()

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def _fake_urlopen(req, timeout=3.5):
        return _FakeResp({
            "chart": {
                "result": [{
                    "meta": {
                        "regularMarketPrice": float(live_price),
                        "previousClose": 1600.0,
                        "regularMarketVolume": 123456,
                        "currency": "INR",
                        "exchangeName": "NSI",
                    }
                }]
            }
        })

    monkeypatch.setattr(server, "get_pg", lambda: pg)
    monkeypatch.setattr(server.urllib.request, "urlopen", _fake_urlopen)

    summary = server.get_virtual_wallet_summary(refresh_quotes=True)
    holding = next(h for h in summary["holdings"] if h["symbol"] == symbol)

    assert Decimal(holding["current_price"]) == live_price.quantize(Decimal("0.01"))
    expected_unrealized = Decimal(holding["units"]) * (live_price - Decimal(holding["avg_buy_price"]))
    assert Decimal(holding["unrealized_pnl"]) == expected_unrealized.quantize(Decimal("0.01"))
    assert Decimal(summary["portfolio"]["unrealized_pnl"]) != Decimal("0.00")

    # Offline fallback must NOT overwrite the real market price with mock numbers
    def _failing_urlopen(req, timeout=3.5):
        raise RuntimeError("network down")

    monkeypatch.setattr(server.urllib.request, "urlopen", _failing_urlopen)
    server.get_live_market_data(f"{symbol}.NS")
    rows = pg._query("SELECT current_price FROM stocks WHERE symbol = %s", (symbol,))
    assert Decimal(str(rows[0]["current_price"])).quantize(Decimal("0.0001")) == live_price
