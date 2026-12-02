import datetime as dt
import unittest
from unittest.mock import patch

import streamlit_app as monitor


class PositionClosureTests(unittest.TestCase):
    def calculate(self, rows):
        with patch.object(monitor.core, "quote_for_symbols", return_value={"MRVL": {"price": 157}}), \
             patch.object(monitor.core, "stock_split_events", return_value={"events": [], "warnings": []}), \
             patch.object(monitor.core, "fx_rates_to_usd", return_value={"to_usd": {"USD": 1, "HKD": 1 / 7.8}}), \
             patch.object(monitor.core, "period_return", return_value=None), \
             patch.object(monitor, "period_return_ytd", return_value=None), \
             patch.object(monitor, "load_dividend_records", return_value=[]):
            return monitor.compute_portfolio_from_trades(rows)

    def opening(self):
        return {"id": "excel-36-buy", "date": "", "source": "initial_excel", "symbol": "MRVL",
                "side": "BUY", "quantity": 100, "price": 301, "fee": 60.2, "currency": "USD"}

    def sale(self, qty=100):
        return {"id": "sale", "date": "2026-11-04", "symbol": "mrvl", "side": "SELL",
                "quantity": qty, "price": 157, "fee": 31.4, "currency": "USD", "broker": "国投"}

    def test_undated_initial_buy_is_not_recreated_after_sale(self):
        result = self.calculate([self.sale(), self.opening()])
        self.assertEqual(result["holdings"], [])
        self.assertEqual(result["projects"][0]["status"], "closed")
        self.assertAlmostEqual(result["account"]["realized_pnl_usd"], -14491.6)
        self.assertAlmostEqual(result["account"]["unrealized_pnl_usd"], 0)
        self.assertEqual(result["transactions"][0]["date"], "")

    def test_partial_sale_retains_only_remaining_shares(self):
        result = self.calculate([self.sale(60), self.opening()])
        self.assertEqual(result["holdings"][0]["quantity"], 40)
        self.assertAlmostEqual(result["holdings"][0]["avg_cost"], 301.602)

    def test_closure_is_independent_for_each_broker(self):
        rows = [self.opening(), self.sale(),
                {"id": "zs-buy", "date": "2026-08-04", "symbol": "MRVL", "side": "BUY",
                 "broker": "浙商", "quantity": 100, "price": 218, "fee": 2},
                {"id": "zs-sell-1", "date": "2026-08-19", "symbol": "MRVL", "side": "SELL",
                 "broker": "浙商", "quantity": 50, "price": 236.4, "fee": 2.26},
                {"id": "zs-sell-2", "date": "2026-10-01", "symbol": "MRVL", "side": "SELL",
                 "broker": "浙商", "quantity": 50, "price": 268.26, "fee": 2.28}]
        result = self.calculate(rows)
        self.assertEqual(result["holdings"], [])
        self.assertAlmostEqual(result["broker_accounts"]["浙商"]["realized_pnl_usd"], 3426.46)
        self.assertAlmostEqual(result["broker_accounts"]["国投"]["realized_pnl_usd"], -14491.6)

    def test_new_trade_still_defaults_date_but_import_does_not(self):
        self.assertEqual(monitor.normalize_trade({**self.sale(), "date": ""})["date"], dt.date.today().isoformat())
        imported = monitor.normalize_trade(self.opening())
        self.assertEqual(monitor.normalize_trade(imported)["date"], "")
        self.assertEqual(monitor.normalize_trade({**self.opening(), "date": "2026-05-20"})["date"], "2026-05-20")

    def test_statement_base_updates_equity_and_return_without_resetting_pnl(self):
        rows = [self.opening(), self.sale()]
        result = self.calculate(rows)
        guotou = result["broker_accounts"]["国投"]
        zheshang = result["broker_accounts"]["浙商"]
        # Guotou base = HKD 4,306,202.33 + USD 7,366.50 at the 7.8 rate used here.
        guotou_base_hkd = 4_306_202.33 + 7_366.50 * 7.8
        # Statement cash items at the same 7.8 rate: currency conversions and interest.
        guotou_cash_usd = (419_509.06 - 3_298_168.76 / 7.8) - 207.81 / 7.8
        self.assertAlmostEqual(guotou["base_hkd"], guotou_base_hkd)
        # Zheshang was funded with USD 255,000.00, translated at the 7.8 rate used here.
        self.assertAlmostEqual(zheshang["base_usd"], 255_000)
        self.assertAlmostEqual(zheshang["base_hkd"], 255_000 * 7.8)
        self.assertAlmostEqual(result["account"]["base_usd"], guotou_base_hkd / 7.8 + 255_000)
        self.assertAlmostEqual(guotou["realized_pnl_usd"], -14491.6)
        self.assertAlmostEqual(guotou["equity_usd"], guotou_base_hkd / 7.8 - 14491.6 + guotou_cash_usd)
        self.assertAlmostEqual(guotou["equity_hkd"], guotou_base_hkd + (guotou_cash_usd - 14491.6) * 7.8, places=4)
        # Funded in USD, so no conversion and no FX PnL.
        self.assertEqual(zheshang["fx_pnl_usd"], 0)
        self.assertAlmostEqual(zheshang["equity_usd"], 255_000)
        self.assertAlmostEqual(zheshang["equity_hkd"], 255_000 * 7.8)
        self.assertAlmostEqual(result["account"]["equity_hkd"], guotou["equity_hkd"] + zheshang["equity_hkd"], places=4)
        self.assertAlmostEqual(guotou["total_pnl_pct"], (guotou_cash_usd - 14491.6) / (guotou_base_hkd / 7.8))
        self.assertAlmostEqual(
            result["account"]["total_pnl_pct"],
            (guotou_cash_usd - 14491.6) / (guotou_base_hkd / 7.8 + 255_000),
        )

    def test_hkd_equity_uses_the_same_live_fx_as_usd_account(self):
        with patch.object(monitor.core, "quote_for_symbols", return_value={}), \
             patch.object(monitor.core, "stock_split_events", return_value={"events": [], "warnings": []}), \
             patch.object(monitor.core, "fx_rates_to_usd", return_value={"to_usd": {"USD": 1, "HKD": 0.125}}), \
             patch.object(monitor.core, "period_return", return_value=None), \
             patch.object(monitor, "period_return_ytd", return_value=None), \
             patch.object(monitor, "load_dividend_records", return_value=[]):
            result = monitor.compute_portfolio_from_trades([])
        # Guotou HKD 4,306,202.33 + USD 7,366.50 and Zheshang USD 255,000 at 8.0,
        # plus Guotou's conversions revalued at 8.0 and its HKD 207.81 interest.
        base_hkd = 4_306_202.33 + (7_366.50 + 255_000) * 8
        cash_hkd = (419_509.06 * 8 - 3_298_168.76) - 207.81
        self.assertAlmostEqual(result["account"]["equity_hkd"], base_hkd + cash_hkd, places=4)
        self.assertAlmostEqual(result["account"]["equity_usd"], (base_hkd + cash_hkd) * 0.125, places=4)
        self.assertAlmostEqual(result["account"]["fx_pnl_usd"], (cash_hkd + 207.81) * 0.125, places=4)
        self.assertAlmostEqual(result["account"]["interest_usd"], -207.81 * 0.125)

    def test_guotou_funding_includes_legacy_net_sales_and_net_dividends_once(self):
        from decimal import Decimal as D
        hkd = D('955878.08') + D('1571809.42') + D('1769329.09') + D('9185.74')
        self.assertEqual(D(str(monitor.BROKER_BASE['国投']['HKD'])), hkd)
        self.assertEqual(D(str(monitor.BROKER_BASE['国投']['USD'])), D('7366.5'))
        # At the 2026-07-31 statement rate this is the previously fixed HKD figure.
        at_july = monitor.broker_base_hkd('国投', {"USD": 1, "HKD": 1 / 7.842})
        self.assertAlmostEqual(at_july, 4_363_970.42, places=2)
        # At the 2026-11-30 statement rate the USD part is worth HKD 60.40 less.
        at_november = monitor.broker_base_hkd('国投', {"USD": 1, "HKD": 1 / 7.8338})
        self.assertAlmostEqual(at_november, 4_363_910.02, places=2)

    def test_guotou_conversions_match_the_statements(self):
        rows = monitor.BROKER_FX_CONVERSIONS["国投"]
        self.assertEqual(len(rows), 18)
        self.assertAlmostEqual(sum(hkd for _, hkd, _ in rows), 3_298_168.76, places=2)
        self.assertAlmostEqual(sum(usd for _, _, usd in rows), 419_509.06, places=2)
        # At the 2026-11-30 statement rate the conversions are HKD 11,818.69 under water.
        fx = {"USD": 1, "HKD": 1 / 7.8338}
        self.assertAlmostEqual(monitor.broker_fx_pnl_usd("国投", fx) * 7.8338, -11_818.69, places=2)
        self.assertAlmostEqual(monitor.broker_interest_usd("国投", fx) * 7.8338, -207.81, places=2)
        self.assertEqual(monitor.broker_interest_usd("浙商", fx), 0)
        self.assertEqual(monitor.broker_fx_pnl_usd("浙商", fx), 0)

    def test_dividends_are_translated_at_the_live_rate(self):
        fx = {"USD": 1, "HKD": 0.125}
        hkd = {"currency": "HKD", "net_amount": 16_427.94, "net_usd": 2_093.85}
        self.assertAlmostEqual(monitor.dividend_net_usd(hkd, fx), 16_427.94 * 0.125)
        usd = {"currency": "USD", "net_amount": 35.5, "net_usd": 35.5}
        self.assertEqual(monitor.dividend_net_usd(usd, fx), 35.5)
        legacy = {"net_usd": 12.3}
        self.assertEqual(monitor.dividend_net_usd(legacy, fx), 12.3)


if __name__ == "__main__":
    unittest.main()
