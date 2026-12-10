"""Canada PRiMA v2 transmission dashboard markup (presentation only)."""

from __future__ import annotations

import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.country_detail._prima_section import (
    fuel_scale_domain,
    render_prima_pressure_block,
    _tx_glance_chip,
)
from scripts.country_detail.render import _esc
from scripts.prima_pressure.transmission_contract import (
    TRANSMISSION_CHANNEL_ENERGY,
    TRANSMISSION_CHANNEL_FOOD,
    TRANSMISSION_CHANNEL_IMPORTED,
    TRANSMISSION_PROVENANCE_LIVE,
    TRANSMISSION_PROVENANCE_RECON,
)


def _horizon(
    *,
    basis: str = "numerical",
    direction: str = "down",
    pp_mid: float | None = 0.1,
    pp_low: float | None = None,
    pp_high: float | None = None,
    roll: str = "",
    ref: str = "baseline",
    coverage: str = "full",
    uncovered: str = "",
) -> dict:
    h: dict = {
        "basis": basis,
        "direction": direction,
        "pp_mid": pp_mid,
        "pp_low": pp_low,
        "pp_high": pp_high,
        "reference_baseline": ref,
        "coverage": coverage,
    }
    if roll:
        h["roll_narrative"] = roll
    if uncovered:
        h["uncovered_interval"] = uncovered
    return h


def _synthetic_tx(
    h1: dict | None = None,
    h3: dict | None = None,
    *,
    provenance: str = TRANSMISSION_PROVENANCE_RECON,
    as_of: str = "2026-11-10",
    script_note: str = "",
) -> dict:
    h1 = h1 or _horizon(pp_mid=-0.12, direction="down", basis="range", pp_low=-0.18, pp_high=-0.06)
    h3 = h3 or _horizon(basis="directional", direction="mixed", pp_mid=None, ref="3m/6m futures missing")
    energy_obs = {
        "metric": "brent_cad",
        "window": {"start": "2026-10-10", "end": "2026-11-10"},
        "decomposition": {"combined": -0.05, "usd_leg": -0.04, "fx_leg": -0.01},
        "flags": [],
    }
    if script_note:
        energy_obs["flags"] = ["fuel_oil_leg_unavailable"]
    return {
        "provenance": provenance,
        "as_of": as_of,
        "cpi_reference_period": "2026-09",
        "status": "ok",
        "status_line": "Transmission status line",
        "headline": {
            "what_changed": "Inputs moved",
            "where_transmitting": "Energy",
            "what_remains": "Fuel remains",
        },
        "summary": {
            "direct_fuel": {"h1_3m": h1, "h3_6m": h3},
            "underlying_core": {
                "direction_h1_3m": "mixed",
                "direction_h3_6m": "neutral",
                "never_numeric": True,
            },
        },
        "channels": {
            TRANSMISSION_CHANNEL_ENERGY: {
                "id": TRANSMISSION_CHANNEL_ENERGY,
                "observed_change": energy_obs,
                "notes": (["Fuel oil leg unavailable"] if script_note else []),
                "remaining": {"h1_3m": h1, "h3_6m": h3},
                "transmission_seen": [],
            },
            TRANSMISSION_CHANNEL_IMPORTED: {
                "id": TRANSMISSION_CHANNEL_IMPORTED,
                "observed_change": {
                    "value": {"ret_3m": 2.5},
                    "window": {"end": "2026-11-10"},
                },
                "remaining": {
                    "h1_3m": {"direction": "up"},
                    "h3_6m": {"direction": "down"},
                },
                "transmission_seen": [
                    {
                        "series_id": "ippi_ex_energy",
                        "period": "2026-10",
                        "release_date": "2026-11-05",
                    }
                ],
            },
            TRANSMISSION_CHANNEL_FOOD: {
                "id": TRANSMISSION_CHANNEL_FOOD,
                "observed_change": {
                    "value": {"ippi_ex_energy": 0.012, "rmpi_ex_crude_energy": -0.008},
                },
                "remaining": {
                    "h1_3m": {"direction": "mixed"},
                    "h3_6m": {"direction": "unavailable"},
                },
                "transmission_seen": [
                    {
                        "series_id": "rmpi_ex_crude_energy",
                        "period": "2026-10",
                        "release_date": "2026-11-05",
                    }
                ],
            },
        },
        "underlying_core_evidence": {},
        "producer_stage": [],
        "policy_context": {"role": "context_only"},
        "missing_inputs": [{"input": "pump_price", "reason": "missing"}] if script_note else [],
    }


def _block(tx: dict, history: list | None = None, current: dict | None = None) -> dict:
    return {
        "transmission": tx,
        "transmission_history": history or [],
        "current": current
        or {
            "direction": "FALLING",
            "subcomponent_directions": {},
            "acceptance_state": "accepted",
        },
        "trend": [],
    }


class PrimaDashboardTests(unittest.TestCase):
    def test_fuel_scale_domain_cases(self) -> None:
        cases = [
            [-0.2, -0.05],
            [0.15, 0.08],
            [0.0],
            [-0.1, 0.2],
            [12.0, -3.0],
        ]
        for vals in cases:
            dom = fuel_scale_domain(vals)
            self.assertIn(0.0, dom["ticks"])
            lo, hi = dom["lo"], dom["hi"]
            span = hi - lo
            step = dom["step"]
            for v in vals:
                x = (v - lo) / span
                self.assertGreaterEqual(x, -1e-9)
                self.assertLessEqual(x, 1 + 1e-9)
                self.assertGreaterEqual(v, lo - 1e-9)
                self.assertLessEqual(v, hi + 1e-9)
            tick = lo
            while tick <= hi + 1e-9:
                self.assertIn(round(tick, 6), [round(t, 6) for t in dom["ticks"]])
                tick += step

    def test_numeric_negative_range_hero(self) -> None:
        h1 = _horizon(basis="range", direction="down", pp_mid=-0.12, pp_low=-0.18, pp_high=-0.06)
        html = render_prima_pressure_block(_block(_synthetic_tx(h1=h1)), _esc)
        self.assertIn("prima-fuel-scale", html)
        self.assertIn("−0.12 pp", html)
        self.assertIn("model assumption range", html)
        self.assertIn("downward · disinflationary", html)
        self.assertIn("not the 2 percent inflation target", html)
        self.assertIn("prima-fuel-range", html)
        self.assertNotIn("-0.00", html)
        self.assertNotIn("−0.00", html)
        self.assertIn(">0.00<", html)

    def test_point_estimate_no_range_rect(self) -> None:
        h1 = _horizon(basis="numerical", pp_mid=0.05, pp_low=0.05, pp_high=0.05, direction="up")
        html = render_prima_pressure_block(_block(_synthetic_tx(h1=h1)), _esc)
        self.assertIn("Point estimate. No separate assumption range.", html)
        self.assertNotIn('class="prima-fuel-range"', html)

    def test_directional_no_scale(self) -> None:
        h1 = _horizon(basis="directional", direction="down", pp_mid=None, ref="listed front")
        h3 = _horizon(basis="directional", direction="mixed", pp_mid=None, ref="if the futures curve is realised")
        html = render_prima_pressure_block(_block(_synthetic_tx(h1=h1, h3=h3)), _esc)
        fuel = html.split("prima-tx-fuel", 1)[1][:500]
        self.assertNotIn("prima-fuel-scale", fuel)
        self.assertNotIn("0.00 pp", fuel)
        self.assertIn("not added to 1–3m", html)
        self.assertIn("if the futures curve is realised", html)

    def test_mixed_negative_pp_uses_roll_not_disinflationary_label(self) -> None:
        h1 = _horizon(
            basis="range",
            direction="mixed",
            pp_mid=-0.18,
            pp_low=-0.2,
            pp_high=-0.16,
            roll="October CPI fuel may still rise",
        )
        html = render_prima_pressure_block(_block(_synthetic_tx(h1=h1)), _esc)
        self.assertIn("prima-fuel-tone-mixed", html)
        self.assertIn("October CPI fuel may still rise", html)
        hero = html.split("prima-tx-fuel", 1)[1].split("prima-tx-fuel-h3", 1)[0]
        self.assertNotIn("disinflationary", hero)

    def test_unavailable_grey_no_scale(self) -> None:
        h1 = _horizon(basis="unavailable", direction="unavailable", pp_mid=None)
        html = render_prima_pressure_block(_block(_synthetic_tx(h1=h1)), _esc)
        self.assertIn("prima-fuel-tone-unavailable", html)
        self.assertIn("Direct fuel 1–3m unavailable", html)
        self.assertNotIn("prima-fuel-scale", html.split("prima-tx-fuel", 1)[1][:300])

    def test_live_cost_share_fallback_caption_is_not_the_tax_point(self) -> None:
        h1 = _horizon(
            basis="range",
            direction="down",
            pp_mid=-0.085,
            pp_low=-0.104,
            pp_high=-0.067,
        )
        h1["range_basis"] = "crude_cost_share 0.35/0.45/0.55"
        tx = _synthetic_tx(h1=h1, provenance=TRANSMISSION_PROVENANCE_LIVE, as_of="2026-12-03")
        html = render_prima_pressure_block(_block(tx), _esc)
        self.assertIn("Live-observed", html)
        caption = html.split("prima-tx-caption", 1)[1][:500]
        self.assertIn("crude-cost-share elasticity", caption)
        self.assertNotIn("1.10 ad-valorem", caption)
        point = _horizon(basis="numerical", direction="down", pp_mid=-0.2, pp_low=-0.2, pp_high=-0.2)
        live_point = _synthetic_tx(h1=point, provenance=TRANSMISSION_PROVENANCE_LIVE)
        point_html = render_prima_pressure_block(_block(live_point), _esc)
        self.assertIn("1.10 ad-valorem", point_html.split("prima-tx-caption", 1)[1][:400])

    def test_partial_and_fuel_oil_omitted(self) -> None:
        h1 = _horizon(
            coverage="partial",
            uncovered="2026-08",
            basis="numerical",
            pp_mid=0.02,
            direction="up",
        )
        html = render_prima_pressure_block(
            _block(_synthetic_tx(h1=h1, script_note="omit")), _esc
        )
        self.assertIn("partial coverage", html)
        self.assertIn("uncovered 2026-08", html)
        self.assertIn("fuel oil leg omitted", html)

    def test_history_segments_and_strips(self) -> None:
        history = [
            {
                "observed_at": "2026-11-01",
                "source_id": "run-a",
                "provenance": TRANSMISSION_PROVENANCE_LIVE,
                "fuel_h1_3m_plot": "numeric",
                "fuel_h1_3m_pp_mid": 0.1,
                "fuel_h1_3m_basis": "numerical",
                "fuel_h1_3m_direction": "up",
                "imported_h1_3m_direction": "mixed",
                "food_h1_3m_direction": "neutral",
                "fuel_h3_6m_direction": "down",
            },
            {
                "observed_at": "2026-11-05",
                "source_id": "run-b",
                "provenance": TRANSMISSION_PROVENANCE_LIVE,
                "fuel_h1_3m_plot": "numeric",
                "fuel_h1_3m_pp_mid": 0.05,
                "fuel_h1_3m_basis": "numerical",
                "fuel_h1_3m_direction": "up",
                "imported_h1_3m_direction": "down",
                "food_h1_3m_direction": "up",
            },
            {
                "observed_at": "2026-11-08",
                "source_id": "run-gap",
                "provenance": TRANSMISSION_PROVENANCE_LIVE,
                "fuel_h1_3m_plot": "gap",
                "fuel_h1_3m_gap_reason": "directional-only",
                "fuel_h1_3m_basis": "directional",
                "fuel_h1_3m_direction": "mixed",
                "imported_h1_3m_direction": "unavailable",
                "food_h1_3m_direction": "unavailable",
            },
            {
                "observed_at": "2026-11-22",
                "source_id": "run-c",
                "provenance": TRANSMISSION_PROVENANCE_RECON,
                "fuel_h1_3m_plot": "numeric",
                "fuel_h1_3m_pp_mid": -0.02,
                "fuel_h1_3m_basis": "numerical",
                "fuel_h1_3m_direction": "down",
                "imported_h1_3m_direction": "neutral",
                "food_h1_3m_direction": "mixed",
            },
            {
                "observed_at": "2026-11-29",
                "source_id": "run-d",
                "provenance": TRANSMISSION_PROVENANCE_RECON,
                "fuel_h1_3m_plot": "numeric",
                "fuel_h1_3m_pp_mid": -0.03,
                "fuel_h1_3m_basis": "numerical",
                "fuel_h1_3m_direction": "down",
                "imported_h1_3m_direction": "neutral",
                "food_h1_3m_direction": "mixed",
            },
        ]
        current = {"acceptance_state": "pending_trader_acceptance", "source_id": "preview-run"}
        html = render_prima_pressure_block(_block(_synthetic_tx(), history, current), _esc)
        self.assertEqual(html.count("prima-fuel-history-seg-live"), 1)
        self.assertEqual(html.count("prima-fuel-history-seg-recon"), 1)
        self.assertIn("prima-fuel-history-seg-live", html)
        self.assertIn("prima-fuel-history-seg-recon", html)
        self.assertIn("prima-fuel-history-marker-live", html)
        self.assertIn("prima-fuel-history-marker-recon", html)
        self.assertIn("prima-fuel-history-strip-imported-dir-mixed", html)
        self.assertIn("prima-fuel-history-strip-imported-dir-unavailable", html)
        self.assertIn("prima-fuel-history-strip-food-dir-stable", html)
        self.assertNotIn("prima-fuel-history-strip-imported-dir-mixed prima-fuel-history-strip-imported-dir-unavailable", html)
        self.assertIn("2026-11-05", html)
        self.assertIn("verified stage 04 preview", html.lower())
        self.assertNotIn('data-prima-fuel-source="preview-run"', html)

    def test_driver_script_escaped(self) -> None:
        tx = _synthetic_tx()
        tx["channels"][TRANSMISSION_CHANNEL_ENERGY]["observed_change"]["window"] = {
            "start": "<script>alert(1)</script>",
            "end": "2026-11-10",
        }
        html = render_prima_pressure_block(_block(tx), _esc)
        self.assertNotIn("<script>alert(1)</script>", html)
        self.assertIn("&lt;script&gt;", html)

    def test_legacy_details_closed_gauge_inside(self) -> None:
        html = render_prima_pressure_block(_block(_synthetic_tx()), _esc)
        self.assertEqual(html.count('data-prima-legacy="v1"'), 1)
        legacy_idx = html.index('data-prima-legacy="v1"')
        legacy_open = html[legacy_idx - 40 : legacy_idx + 80]
        self.assertIn("prima-legacy-details", legacy_open)
        self.assertNotIn(" open", legacy_open)
        pre = html[:legacy_idx]
        post = html[legacy_idx:]
        self.assertNotIn("data-prima-gauge", pre)
        self.assertIn("data-prima-gauge", post)
        self.assertIn("Inflation pressure proxy", post)

    def test_glance_mixed_excludes_pp(self) -> None:
        tx = _synthetic_tx(
            h1=_horizon(basis="range", direction="mixed", pp_mid=-0.18, pp_low=-0.2, pp_high=-0.16)
        )
        chip = _tx_glance_chip(tx)
        self.assertIn("mixed", chip.lower())
        self.assertNotIn("pp", chip.lower())

    def test_no_none_leaks_in_tx_section(self) -> None:
        html = render_prima_pressure_block(_block(_synthetic_tx()), _esc)
        tx = html.split('data-prima-tx="v2"', 1)[1].split("data-prima-legacy", 1)[0]
        self.assertNotRegex(tx, r"\bNone\b")
        self.assertNotRegex(tx, r"\bnull\b")
        self.assertNotIn("()", tx)


if __name__ == "__main__":
    unittest.main()