"""Unit tests for bind receipt computation, sandbox entrypoint, and strategy rules."""

from __future__ import annotations

import os
from pathlib import Path
import tempfile
import unittest

import sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from bot.bind import compute_bind_nonce, resolve_limit_price
from bot.strategy import (
    ActivePosition,
    SymbolSnapshot,
    compute_symbol_snapshot,
    evaluate_entries,
    evaluate_exits,
)
from bot.trader import compute_partial_sell_qty
from main import copy_bind_receipt


class TestPredictedBot(unittest.TestCase):
    def test_bind_nonce_format(self) -> None:
        nonce = compute_bind_nonce("predicted-crypto-race-02", "acc_123", "agt_abc")
        self.assertRegex(nonce, r"^mf1:[a-z2-7]{40}$")
        self.assertEqual(len(nonce), 44)
        self.assertEqual(nonce, compute_bind_nonce("predicted-crypto-race-02", "acc_123", "agt_abc"))

    def test_resolve_limit_price(self) -> None:
        self.assertEqual(resolve_limit_price("BTC-USD"), "1")
        self.assertEqual(resolve_limit_price("ETH-USD", ref_price="1500"), "300.00")

    def test_sandbox_copy_deterministic(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            bot_dir = Path(td) / "bot"
            out1 = Path(td) / "out1"
            out2 = Path(td) / "out2"
            bot_dir.mkdir()
            (bot_dir / "PREDICTED.json").write_text(
                '{"handle":"test","order":{"id":"ord_1"},"receipt":{"signature":"sig_1"}}\n',
                encoding="utf-8",
            )
            self.assertEqual(copy_bind_receipt(bot_dir, out1), 0)
            self.assertEqual(copy_bind_receipt(bot_dir, out2), 0)
            self.assertEqual((out1 / "PREDICTED.json").read_bytes(), (out2 / "PREDICTED.json").read_bytes())

    def test_sandbox_rejects_incomplete_receipt(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            bot_dir = Path(td) / "bot"
            out_dir = Path(td) / "out"
            bot_dir.mkdir()
            (bot_dir / "PREDICTED.json").write_text('{"handle":"test"}\n', encoding="utf-8")
            self.assertEqual(copy_bind_receipt(bot_dir, out_dir), 1)

    def test_surge_entry_and_trailing_exit(self) -> None:
        closes = [100.0] * 240
        highs = [100.1] * 240
        vols = [2000.0] * 240
        snap = compute_symbol_snapshot(
            "ALGO-USD",
            closes,
            highs,
            vols,
            live_price=101.0,
            live_5m_ret=0.0095,
            live_5m_vol=40000.0,
            live_1m_ret=0.004,
            live_1m_vol=9000.0,
        )
        assert snap is not None
        btc = SymbolSnapshot("BTC-USD", 45000.0, 0.001, 0.002, 0.003, 0.004, 0.01, 0.001, 45100.0, 300000.0, 1.1)
        eth = SymbolSnapshot("ETH-USD", 1470.0, 0.001, 0.002, 0.003, 0.004, 0.01, 0.001, 1475.0, 200000.0, 1.1)
        noisy = SymbolSnapshot("STRK-USD", 0.50, 0.002, 0.0085, 0.01, 0.012, 0.01, 0.005, 0.495, 50000.0, 4.0, sig_5m=0.0050)
        snaps = {"ALGO-USD": snap, "STRK-USD": noisy, "BTC-USD": btc, "ETH-USD": eth}
        entries = evaluate_entries(snaps, set(), {}, 1000.0, 60.0, 0.0, 0)
        self.assertEqual([e.symbol for e in entries], ["ALGO-USD"])
        self.assertEqual(entries[0].tag, "super_surge")
        self.assertGreater(entries[0].target_frac, 0.35)

        pos_tp1 = ActivePosition("ALGO-USD", "100", 100.0, 101.45, 100.0, 101.45, 500.0, "super_surge", partial_tp1_done=False)
        exits_tp1 = evaluate_exits([pos_tp1], {"ALGO-USD": SymbolSnapshot("ALGO-USD", 101.45, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 101.45, 5000.0, 1.0)}, 600.0, 50.0)
        self.assertEqual(len(exits_tp1), 1)
        self.assertAlmostEqual(exits_tp1[0].fraction, 0.5)
        self.assertEqual(compute_partial_sell_qty("100.0", 0.5, {"min_qty": "1", "qty_increment": "0.1"}), "50.0")

        pos = ActivePosition("ALGO-USD", "50", 50.0, 100.5, 100.0, 101.2, 500.0, "super_surge", partial_tp1_done=True)
        exits = evaluate_exits([pos], {"ALGO-USD": SymbolSnapshot("ALGO-USD", 100.8, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 101.2, 5000.0, 1.0)}, 600.0, 50.0)
        self.assertEqual(len(exits), 1)
        self.assertIn("trail", exits[0].reason)


if __name__ == "__main__":
    unittest.main()
