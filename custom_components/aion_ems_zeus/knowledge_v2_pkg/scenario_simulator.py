"""Recommendation-only scenario comparison for AION EMS Zeus."""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from ..flow_access import flow_w
from ..finance_evidence import fixed_projection_rates, projected_value


class ScenarioSimulator:
    """Compare advisory execution choices without calling Home Assistant services."""

    def __init__(self, event_bus, core) -> None:
        self.event_bus = event_bus
        self.core = core
        self._summary: dict[str, Any] = {
            "status": "Waiting",
            "mode": "recommendation_only",
            "control_permission": False,
            "scenarios": [],
        }

    @staticmethod
    def _number(value: Any, default: float = 0.0) -> float:
        try:
            return float(value)
        except (TypeError, ValueError):
            return default

    def refresh(self) -> dict[str, Any]:
        decision = self.core.decision_engine.summary() or {}
        opportunities = decision.get("eligible_opportunities") or decision.get("opportunities") or []
        opportunity = opportunities[0] if isinstance(opportunities, list) and opportunities else {}
        title = str(opportunity.get("title") or "No verified opportunity")
        target = str(opportunity.get("target_name") or "")
        confidence = int(self._number(opportunity.get("confidence_percent"), 0))
        export_w = flow_w(self.core.energy_flow.summary(), "grid_export_power", 0.0)
        rated_w = self._number(opportunity.get("rated_power_w"), export_w if export_w > 0 else 1000)
        covered_w = min(max(0, export_w), max(0, rated_w))
        duration_h = max(0.25, self._number(opportunity.get("estimated_duration_hours"), 1.0))
        solar_kwh = covered_w * duration_h / 1000
        load_kwh = max(rated_w, covered_w) * duration_h / 1000
        import_kwh = max(0.0, load_kwh - solar_kwh)
        finance = self.core.finance.summary() or {}
        import_rate, export_rate = fixed_projection_rates(finance)
        spread = import_rate - export_rate if None not in (import_rate, export_rate) else None
        later_solar = solar_kwh * 0.55
        later_import = max(0.0, load_kwh - later_solar)
        night_import = load_kwh

        def scenario(identifier: str, label: str, window: str, solar: float, grid_import: float,
                     export_reduction: float, cost: float | None, saving: float | None, score: int, risk: str, note: str) -> dict[str, Any]:
            return {
                "id": identifier, "label": label, "window": window,
                "solar_used_kwh": round(solar, 2), "grid_import_kwh": round(grid_import, 2),
                "export_reduction_kwh": round(export_reduction, 2), "battery_impact_kwh": 0.0,
                "estimated_cost": round(cost, 2) if cost is not None else None,
                "estimated_saving": round(saving, 2) if saving is not None else None,
                "confidence_percent": max(0, min(99, confidence - (0 if identifier == "now" else 4))),
                "scenario_score": max(0, min(100, score)), "risk": risk, "note": note,
            }

        if opportunity:
            scenarios = [
                scenario("now", "Run now", str(opportunity.get("best_window") or "Now"), solar_kwh, import_kwh,
                         solar_kwh, projected_value(import_kwh, import_rate), projected_value(solar_kwh, spread), 96, "Low", "Uses the currently measured solar surplus."),
                scenario("later", "Run later", "Next forecast window", later_solar, later_import,
                         later_solar, projected_value(later_import, import_rate), projected_value(later_solar, spread), 78, "Medium", "Solar coverage may fall before execution."),
                scenario("offpeak", "Run off-peak", "Cheapest tariff window", 0.0, night_import,
                         0.0, None, None, 70, "Low", "Pricing requires a verified off-peak interval."),
                scenario("none", "Do nothing", "No execution", 0.0, 0.0,
                         0.0, 0.0, 0.0, 35, "None", "Keeps current operation and exports any available surplus."),
            ]
            scenarios.sort(key=lambda item: item["scenario_score"], reverse=True)
            best = scenarios[0]
            status = "Ready"
        else:
            scenarios = []
            best = None
            status = "Waiting for a verified opportunity"

        self._summary = {
            "status": status,
            "mode": "recommendation_only",
            "control_permission": False,
            "title": title,
            "target_name": target or None,
            "opportunity_id": opportunity.get("id") if opportunity else None,
            "best_scenario": best,
            "scenarios": scenarios,
            "assumptions": {
                "duration_hours": round(duration_h, 2),
                "estimated_load_kwh": round(load_kwh, 2),
                "import_price_per_kwh": import_rate,
                "export_price_per_kwh": export_rate,
                "offpeak_price_per_kwh": None,
            },
            "measurement_note": "Scenario values are estimates for decision support. Zeus does not execute devices or call control services.",
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        return self._summary

    def summary(self) -> dict[str, Any]:
        return self._summary
