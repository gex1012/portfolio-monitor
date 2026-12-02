import unittest

from streamlit.testing.v1 import AppTest


HARNESS = '''
import streamlit_app as app
from unittest.mock import patch
from contextlib import ExitStack
with ExitStack() as stack:
    for target, name, value in [
        (app.core, "stock_split_events", {"events": [], "warnings": []}),
        (app.core, "quote_for_symbols", {}),
        (app.core, "fx_rates_to_usd", {"to_usd": {"USD": 1, "HKD": 0.125}}),
        (app.core, "period_return", None),
        (app, "period_return_ytd", None),
        (app, "load_dividend_records", []),
        (app, "render_index_strip", None),
        (app, "render_holding_date_alerts", None),
    ]:
        stack.enter_context(patch.object(target, name, return_value=value))
    app.render_overview(app.compute_portfolio_from_trades([]))
'''


class EquityViewTests(unittest.TestCase):
    def test_total_and_broker_equity_show_hkd_and_usd(self):
        app = AppTest.from_string(HARNESS, default_timeout=20).run()
        self.assertEqual(len(app.exception), 0)
        self.assertTrue(any(metric.label == "Account Equity (USD)" for metric in app.metric))
        self.assertTrue(any("HK$6,405,134.33" in caption.value for caption in app.caption))
        table = app.dataframe[0].value
        self.assertIn("Equity (USD)", table.columns)
        self.assertIn("Equity (HKD)", table.columns)
        # Initial equity 6,405,134.33 at HKD 8 per USD, plus Guotou's conversions
        # revalued at 8 (57,903.72) less its 207.81 interest.
        self.assertAlmostEqual(table["Equity (HKD)"].sum(), 6_405_134.33 + 57_903.72 - 207.81, places=2)
        self.assertIn("FX PnL", table.columns)
        self.assertIn("Interest", table.columns)
        by_broker = table.set_index("Broker")
        self.assertAlmostEqual(by_broker.loc["国投", "FX PnL"], 57_903.72 * 0.125, places=2)
        self.assertAlmostEqual(by_broker.loc["国投", "Interest"], -207.81 * 0.125, places=2)
        self.assertEqual(by_broker.loc["浙商", "FX PnL"], 0)
        self.assertTrue(any(c.value.startswith("FX PnL:") for c in app.caption))

    def test_initial_equity_shown_for_each_broker_and_total(self):
        app = AppTest.from_string(HARNESS, default_timeout=20).run()
        self.assertEqual(len(app.exception), 0)
        table = app.dataframe[0].value.set_index("Broker")
        # The harness rate is HKD 8 per USD: 4,306,202.33 + 7,366.50 * 8.
        self.assertAlmostEqual(table.loc["国投", "Initial Equity (HKD)"], 4_365_134.33)
        # Zheshang: USD 255,000 deposit at the harness rate of 8.
        self.assertAlmostEqual(table.loc["浙商", "Initial Equity (HKD)"], 2_040_000.0)
        self.assertAlmostEqual(table.loc["浙商", "Initial Equity (USD)"], 255_000.0)
        self.assertAlmostEqual(table.loc["国投", "Initial Equity (USD)"], 4_306_202.33 * 0.125 + 7_366.50)
        self.assertNotIn("Base", table.columns)
        caption = next(c.value for c in app.caption if c.value.startswith("Initial Equity"))
        for text in ["HK$6,405,134.33", "国投 HK$4,365,134.33", "浙商 HK$2,040,000.00", "国投 $7,366.50", "浙商 $255,000.00"]:
            self.assertIn(text, caption)


if __name__ == "__main__":
    unittest.main()
