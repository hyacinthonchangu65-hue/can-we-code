import os
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("DASHBOARD_DB", str(Path(tempfile.gettempdir()) / "okx-dashboard-tests.sqlite3"))

import app


class DashboardSafetyTests(unittest.TestCase):
    def test_signed_sessions_reject_tampering_and_expiration(self):
        now = str(int(app.time.time()))
        valid = app.signed_session(now)
        self.assertTrue(app.valid_session(valid))
        self.assertFalse(app.valid_session(valid + "tampered"))
        self.assertFalse(app.valid_session(app.signed_session(str(int(app.time.time()) - app.SESSION_TTL - 1))))

    def test_position_notional_uses_positions_only_for_requested_pair(self):
        positions = [
            {"instId": "BTC-USDT", "pos": "0.01", "markPx": "50000"},
            {"instId": "ETH-USDT", "pos": "1", "markPx": "3000"},
        ]
        self.assertEqual(app.position_notional("BTC-USDT", positions, 1), 500)

    def test_okx_nonzero_response_is_an_error(self):
        with self.assertRaisesRegex(RuntimeError, "place order failed"):
            app.OKXGateway._checked({"code": "51000", "msg": "Rejected"}, "place order")

    def test_daily_pnl_reads_past_the_first_hundred_bills(self):
        now = str(int(app.time.time() * 1000))

        class Bills:
            calls = 0

            def get_account_bills(self, **kwargs):
                self.calls += 1
                if self.calls == 1:
                    return {"code": "0", "data": [
                        {"billId": str(index), "ts": now, "ccy": "USDT", "pnl": "-1"}
                        for index in range(100)
                    ]}
                return {"code": "0", "data": [
                    {"billId": "101", "ts": now, "ccy": "USDT", "pnl": "-1"},
                    {"billId": "102", "ts": now, "ccy": "USDT", "pnl": "-1"},
                ]}

        gateway = app.OKXGateway()
        bills = Bills()
        gateway._private_apis = lambda: (bills, None)
        self.assertEqual(gateway.today_pnl(), -102)
        self.assertEqual(bills.calls, 2)

    def test_strategy_rejects_long_period_not_greater_than_short(self):
        with self.assertRaises(ValueError):
            app.StrategySettings(short_period=21, long_period=21)

    def test_trade_size_must_fit_maximum_position(self):
        body = {
            "strategy": {**app.DEFAULT_SETTINGS["strategy"], "trade_size_usdt": 101},
            "risk": app.DEFAULT_SETTINGS["risk"],
        }
        with self.assertRaisesRegex(ValueError, "cannot exceed"):
            app.SettingsUpdate(**body)

    def test_strategy_requires_usdt_quote_for_risk_sizing(self):
        with self.assertRaises(ValueError):
            app.StrategySettings(inst_id="BTC-USDC")


class FakeGateway:
    credentials_configured = True

    def __init__(self, base_amount=0, order_state="filled", fill_size="0",
                 price="10", pnl=0):
        self.base_amount = base_amount
        self.order_state = order_state
        self.fill_size = fill_size
        self.price = price
        self.pnl = pnl
        self.place_calls = 0

    def candles(self, inst_id, timeframe, limit):
        closes = [10, 10, 10, 10, 9, 8, 7, 11]
        rows = [[str(index), str(close), str(close), str(close), str(close),
                 "1", "1", "1", "1"] for index, close in enumerate(closes)]
        return list(reversed(rows))

    def ticker(self, inst_id):
        return {"last": self.price}

    def today_pnl(self):
        return self.pnl

    def pending_orders(self, inst_type):
        return []

    def positions(self):
        return []

    def balance(self):
        return {"details": [{"ccy": "BTC", "eq": str(self.base_amount)}]}

    def place_market(self, inst_id, side, size):
        self.place_calls += 1
        return {"ordId": "test-order"}

    def order_details(self, inst_id, order_id):
        return {
            "state": self.order_state,
            "accFillSz": self.fill_size,
            "avgPx": "10",
        }

    def available_base(self, base_ccy):
        return self.base_amount


class StrategyRiskTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.old_store = app.store
        self.old_gateway = app.gateway
        app.bot_stop.clear()
        app.store = app.Store(Path(self.temp_dir.name) / "risk-test.sqlite3")
        app.store.save_setting("strategy", {
            "inst_id": "BTC-USDT",
            "short_period": 2,
            "long_period": 3,
            "timeframe": "1m",
            "trade_size_usdt": 25,
        })
        app.store.save_setting("risk", {
            "max_position_usdt": 30,
            "daily_loss_limit_usdt": 25,
            "stop_loss_pct": 2,
        })

    async def asyncTearDown(self):
        app.store = self.old_store
        app.gateway = self.old_gateway
        app.bot_stop.clear()
        self.temp_dir.cleanup()

    async def test_position_limit_blocks_buy_before_order_submission(self):
        fake = FakeGateway(base_amount=1)
        app.gateway = fake
        await app.execute_strategy_once()
        self.assertEqual(fake.place_calls, 0)
        history = app.store.history()
        self.assertTrue(any("maximum position size" in item["message"] for item in history["events"]))

    async def test_order_is_not_recorded_filled_without_fill_size(self):
        fake = FakeGateway(base_amount=0, order_state="filled", fill_size="0")
        app.gateway = fake
        app.store.save_setting("risk", {
            "max_position_usdt": 100,
            "daily_loss_limit_usdt": 25,
            "stop_loss_pct": 2,
        })
        await app.execute_strategy_once()
        order = app.store.history()["orders"][0]
        self.assertEqual(order["state"], "filled_unverified")
        self.assertEqual(app.store.state("position_qty:BTC-USDT", "0"), "0")

    async def test_daily_loss_limit_is_checked_even_without_a_new_candle(self):
        fake = FakeGateway(pnl=-30)
        app.gateway = fake
        app.store.save_state("last_candle", "7")
        await app.execute_strategy_once()
        self.assertTrue(app.bot_stop.is_set())
        self.assertEqual(fake.place_calls, 0)

    async def test_stop_loss_is_checked_even_without_a_new_candle(self):
        fake = FakeGateway(base_amount=1, fill_size="1", price="9.5")
        app.gateway = fake
        app.store.save_state("last_candle", "7")
        app.store.save_state("position_qty:BTC-USDT", "1")
        app.store.save_state("entry_price:BTC-USDT", "10")
        await app.execute_strategy_once()
        self.assertEqual(fake.place_calls, 1)


if __name__ == "__main__":
    unittest.main()
