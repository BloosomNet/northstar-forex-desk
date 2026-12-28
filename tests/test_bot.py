import importlib.util
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

ENTRY = Path(__file__).resolve().parent.parent


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


bot = load_module("forex_bot", ENTRY / "python" / "main.py")
bind = load_module("forex_bind", ENTRY / "python" / "bind.py")
entrypoint = load_module("forex_entrypoint", ENTRY / "main.py")


def rising_closes(start=1.10, step=0.0002, count=30):
    return [start + step * i for i in range(count)]


class SignalTests(unittest.TestCase):
    def test_rising_market_is_active_long(self):
        signal = bot.compute_signal(rising_closes())
        self.assertTrue(signal.active)
        self.assertGreater(signal.score, 0)
        self.assertGreater(signal.strength, 0)

    def test_flat_market_is_inactive(self):
        signal = bot.compute_signal([1.10] * 30)
        self.assertFalse(signal.active)
        self.assertEqual(signal.strength, 0.0)

    def test_too_few_closes_rejected(self):
        with self.assertRaises(ValueError):
            bot.compute_signal([1.10] * 10)


class SizingTests(unittest.TestCase):
    def test_targets_respect_gross_cap(self):
        signals = {s: bot.compute_signal(rising_closes()) for s in bot.PAIRS}
        targets = bot.compute_targets(signals, 100000.0)
        self.assertLessEqual(sum(abs(v) for v in targets.values()), 12000.0 + 1e-9)
        for value in targets.values():
            self.assertLessEqual(abs(value), 3000.0)

    def test_flatten_targets_zero(self):
        signals = {s: bot.compute_signal(rising_closes()) for s in bot.PAIRS}
        self.assertTrue(all(v == 0.0 for v in bot.compute_targets(signals, 100000.0, flatten=True).values()))

    def test_plan_order_quote_usd_pair(self):
        order, reason = bot.plan_order("EUR-USD.MASSIVE_FX", 2500.0, 0.0, 1.25, 100000.0)
        self.assertEqual(reason, "order")
        self.assertEqual(order["side"], "buy")
        self.assertEqual(order["qty"], "2000")
        self.assertEqual(order["asset_class"], "fx")

    def test_plan_order_base_usd_pair(self):
        order, _ = bot.plan_order("USD-CAD.MASSIVE_FX", -1500.0, 0.0, 1.40, 100000.0)
        self.assertEqual(order["side"], "sell")
        self.assertEqual(order["qty"], "1500")

    def test_small_delta_skipped_and_unknown_symbol_rejected(self):
        self.assertIsNone(bot.plan_order("EUR-USD.MASSIVE_FX", 50.0, 0.0, 1.10, 100000.0)[0])
        self.assertIsNone(bot.plan_order("BTC-USD", 5000.0, 0.0, 90000.0, 100000.0)[0])


class TaggingTests(unittest.TestCase):
    def test_counter_recovery(self):
        orders = [{"client_order_id": "mf1.abcd1234.7"},
                  {"client_order_id": "mf1.abcd1234.3"},
                  {"client_order_id": "mf1:bindnonce"},
                  {"client_order_id": "mf1.ffff0000.99"}]
        self.assertEqual(bot.extract_max_counter(orders, "abcd1234"), 7)
        self.assertEqual(bot.format_client_order_id("abcd1234", 8), "mf1.abcd1234.8")

    def test_commit8_validation(self):
        self.assertEqual(bot.validate_commit8("ABCD1234"), "abcd1234")
        with self.assertRaises(ValueError):
            bot.validate_commit8("xyz")


class SessionTests(unittest.TestCase):
    def test_fx_session_open(self):
        clock = {"classes": [{"asset_class": "fx", "open": True,
                              "takes_market_orders": True, "session": "regular"}]}
        self.assertTrue(bot.fx_session_open(clock))
        clock["classes"][0]["session"] = "closed"
        self.assertFalse(bot.fx_session_open(clock))


class BindTests(unittest.TestCase):
    def test_nonce_shape_and_order(self):
        nonce = bind.bind_nonce("predicted-forex-week-01", "acct", "agt_x")
        self.assertTrue(nonce.startswith("mf1:"))
        self.assertEqual(len(nonce), 44)
        order = bind.bind_order(nonce)
        self.assertEqual(order["symbol"], "BTC-USD")
        self.assertEqual(order["limit_price"], "1")


class EntrypointTests(unittest.TestCase):
    def test_byte_identical_copy(self):
        with tempfile.TemporaryDirectory() as tmp:
            bot_dir = Path(tmp) / "bot"
            out_dir = Path(tmp) / "out"
            bot_dir.mkdir()
            payload = {"handle": "northstar-forex-desk-k5ma", "order": {}, "receipt": {}}
            raw = (json.dumps(payload, indent=2) + "\n").encode()
            (bot_dir / "PREDICTED.json").write_bytes(raw)
            destination = entrypoint.copy_receipt(bot_dir, out_dir)
            self.assertEqual(destination.read_bytes(), raw)


if __name__ == "__main__":
    unittest.main()
