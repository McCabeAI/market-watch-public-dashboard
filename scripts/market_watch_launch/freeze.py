"""Stage 04 — trusted review freeze at the manual launch timestamp."""

from __future__ import annotations

import json
from copy import deepcopy
from datetime import datetime
from pathlib import Path
from typing import Any

from scripts.market_watch_launch import contract
from scripts.market_watch_launch.contract import LAUNCHER_ID, LEGACY_SCHEDULE_ID
from scripts.market_watch_launch.lineage import apply_lineage_to_macro_hard
from scripts.overnight.clock import isoformat
from scripts.overnight.constants import FIXTURE_MARKET_STATE
from scripts.overnight.delta import compute_delta
from scripts.overnight.errors import EvidenceBoundaryError, OvernightError, SchemaError
from scripts.overnight.evidence import freeze_snapshot, require_snapshot
from scripts.overnight.ledger import load_or_create
from scripts.overnight.mark_admission import frozen_permission_fields
from scripts.overnight.store import OvernightStore
from scripts.run_state.replay import ScoreConflict, reject_unequal_score_copies

STAGE = "04_freeze"
PRIOR_STAGE = "03_quality_gate"


def _overnight_run_id(launch: dict[str, Any]) -> str:
    ident = launch.get("overnight_run_id")
    if ident:
        return ident
    session = launch["session_date"].replace("-", "")
    return f"overnight-{session}"


def _prior_failed(launch: dict[str, Any], *, input_sha256: str | None) -> dict[str, Any] | None:
    prior = (launch.get("stages") or {}).get(PRIOR_STAGE) or {}
    if prior.get("status") != "succeeded":
        return contract.stage_receipt(
            STAGE,
            status="failed",
            input_sha256=input_sha256,
            reason="prior_stage_not_verified",
        )
    return None


def _offline_and_market_state(launch: dict[str, Any], ctx: dict[str, Any]) -> tuple[bool, Path | None]:
    mode = (launch.get("request") or {}).get("mode", "fixture")
    offline = mode != "live"
    req_path = (launch.get("request") or {}).get("market_state_path")
    if req_path:
        return offline, Path(req_path)
    if offline:
        return True, Path(ctx["root"]) / FIXTURE_MARKET_STATE
    return False, None


def apply_macro_overlay(
    families: dict[str, Any],
    launch: dict[str, Any],
    *,
    launch_dir: Path | None = None,
) -> dict[str, Any]:
    ingest = ((launch.get("stages") or {}).get("01_ingest") or {}).get("details") or {}
    rows = ingest.get("rows")
    lineage_summary = ingest.get("lineage")
    if not rows:
        if launch_dir is not None and lineage_summary:
            families = apply_lineage_to_macro_hard(families, launch_dir, lineage_summary)
        return _attach_au_labor_leading(families, launch)
    try:
        from scripts.market_watch_launch import quality_gate as qg

        if hasattr(qg, "apply_macro_overlay") and isinstance(rows, list):
            if launch_dir is not None and lineage_summary:
                families = apply_lineage_to_macro_hard(families, launch_dir, lineage_summary)
            out = qg.apply_macro_overlay(families, rows)
            return _attach_au_labor_leading(out, launch)
    except Exception:
        pass
    out = deepcopy(families)
    macro = dict(out.get("macro_hard") or {})
    extra = dict(macro.get("extra") or {})
    extra["ingested"] = rows
    notes = list(macro.get("notes") or [])
    notes.append(f"manual launch ingest overlay: {len(rows)} row(s)")
    macro["extra"] = extra
    macro["notes"] = notes
    out["macro_hard"] = macro
    if launch_dir is not None and lineage_summary:
        out = apply_lineage_to_macro_hard(out, launch_dir, lineage_summary)
    return _attach_au_labor_leading(out, launch)


def _attach_au_labor_leading(families: dict[str, Any], launch: dict[str, Any]) -> dict[str, Any]:
    """Copy the ingest evidence block onto macro_hard without altering score fields."""
    ingest = ((launch.get("stages") or {}).get("01_ingest") or {}).get("details") or {}
    packet = ingest.get("au_labor_evidence")
    if not isinstance(packet, dict):
        return families
    from scripts.macro_ingestion.au_labor_handoff import attach_leading_to_families

    return attach_leading_to_families(families, packet)


def _trade_permissions(launch: dict[str, Any]) -> dict[str, Any]:
    gate = (((launch.get("stages") or {}).get("03_quality_gate") or {}).get("details") or {})
    country_rows = gate.get("countries") if isinstance(gate.get("countries"), dict) else {}
    return {
        "coverage": gate.get("coverage"),
        "eligible": bool(gate.get("eligible")),
        "trade_eligible_countries": list(gate.get("trade_eligible_countries") or []),
        "blocked_expressions": list(gate.get("blocked_expressions") or []),
        "blocked_legs": list(gate.get("blocked_legs") or []),
        "partial_legs": list(gate.get("partial_legs") or []),
        "partial_expressions": list(gate.get("partial_expressions") or []),
        "blocked_sources": list(gate.get("blocked_sources") or []),
        **({"fx_leg_status": gate.get("fx_leg_status")} if gate.get("fx_leg_status") else {}),
        "research_coverage_gaps": list(gate.get("research_coverage_gaps") or []),
        "research_coverage_series": list(gate.get("research_coverage_series") or []),
        "countries": {
            code: {
                "eligible": bool((country_rows.get(code) or {}).get("eligible")),
                "scored_status": (country_rows.get(code) or {}).get("scored_status"),
                "gaps": list((country_rows.get(code) or {}).get("gaps") or []),
                **(
                    {"sovereign_admission": (country_rows.get(code) or {}).get("sovereign_admission")}
                    if (country_rows.get(code) or {}).get("sovereign_admission")
                    else {}
                ),
            }
            for code in sorted(country_rows)
        },
        "source_health": list(gate.get("source_health") or []),
        "expansion_rule": "country_and_expression_specific",
        **frozen_permission_fields(gate),
        **{
            key: gate[key]
            for key in ("trader_eligible", "research_eligible", "trader_execution", "trader_block_reason")
            if key in gate
        },
    }


def _write_collect_with_overlay(
    store: OvernightStore, run_id: str, launch: dict[str, Any], launch_dir: Path
) -> None:
    collect = store.read_artifact(run_id, "collect.json")
    families = apply_macro_overlay(collect.get("families") or {}, launch, launch_dir=launch_dir)
    macro_hard = families.get("macro_hard") or {}
    extra_scores = (macro_hard.get("extra") or {}).get("temperature_scores")
    if isinstance(extra_scores, dict):
        macro_hard = {**macro_hard, "temperature_scores": extra_scores}
        families = {**families, "macro_hard": macro_hard}
    collect = {**collect, "families": families, "trade_permissions": _trade_permissions(launch)}
    if isinstance(extra_scores, dict):
        collect["temperature_scores"] = extra_scores
    store.write_artifact(run_id, "collect.json", collect)


def _overlay_delta_artifact(
    store: OvernightStore, run_id: str, filename: str, launch: dict[str, Any], launch_dir: Path
) -> None:
    if not store.has_artifact(run_id, filename):
        return
    delta = store.read_artifact(run_id, filename)
    families = apply_macro_overlay(delta.get("families") or {}, launch, launch_dir=launch_dir)
    macro_hard = families.get("macro_hard") or {}
    extra_scores = (macro_hard.get("extra") or {}).get("temperature_scores")
    if isinstance(extra_scores, dict):
        macro_hard = {**macro_hard, "temperature_scores": extra_scores}
        families = {**families, "macro_hard": macro_hard}
    store.write_artifact(run_id, filename, {**delta, "families": families})


def _lineage_binding_fields(launch: dict[str, Any]) -> dict[str, Any]:
    ingest = ((launch.get("stages") or {}).get("01_ingest") or {}).get("details") or {}
    lineage = ingest.get("lineage") or {}
    fields: dict[str, Any] = {}
    if lineage.get("score_state_sha256"):
        fields["score_state_sha256"] = lineage["score_state_sha256"]
    if lineage.get("provenance_sha256"):
        fields["provenance_sha256"] = lineage["provenance_sha256"]
    return fields


def _gate_cutoff_fields(launch: dict[str, Any], launch_as_of: str | None) -> tuple[str | None, dict[str, Any]]:
    """Return (failure_reason, cutoff_fields) when gate bound a cutoff."""
    gate_details = (((launch.get("stages") or {}).get(PRIOR_STAGE) or {}).get("details") or {})
    gate_cutoff = gate_details.get("cutoff_at")
    if gate_cutoff is None:
        return None, {}
    if launch_as_of != gate_cutoff:
        return "cutoff_mismatch", {}
    fields = {
        "cutoff_at": gate_cutoff,
        "freeze_cutoff": gate_details.get("freeze_cutoff") or gate_cutoff,
        "policy_version": "quality-policy/1",
    }
    return None, fields


def _gate_canonical_binding_fields(
    launch: dict[str, Any], ctx: dict[str, Any]
) -> tuple[str | None, dict[str, Any]]:
    """Bind score hash and state ids from the quality gate when present."""
    gate_details = (((launch.get("stages") or {}).get(PRIOR_STAGE) or {}).get("details") or {})
    fields: dict[str, Any] = {}
    gate_score = gate_details.get("score_state_sha256")
    if gate_score:
        ctx_score = ctx.get("score_state_sha256")
        if ctx_score is not None and str(ctx_score) != str(gate_score):
            return "score_mismatch", {}
        fields["score_state_sha256"] = gate_score
    state_ids = gate_details.get("state_ids")
    if isinstance(state_ids, list) and state_ids:
        fields["state_ids"] = list(state_ids)
    return None, fields


def _verify_score_payload(snapshot: dict[str, Any]) -> None:
    hashes: list[str] = []

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                if key == "temperature_scores" and isinstance(value, dict):
                    hashes.append(value)
                walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(snapshot)
    if len(hashes) >= 2:
        reject_unequal_score_copies(snapshot)


def run(launch: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
    input_sha = launch.get("base_packet_sha256")
    blocked = _prior_failed(launch, input_sha256=input_sha)
    if blocked:
        return blocked
    q = (launch.get("stages") or {}).get(PRIOR_STAGE) or {}
    if q.get("status") != "succeeded":
        return contract.stage_receipt(
            STAGE,
            status="failed",
            input_sha256=input_sha,
            reason="prior_stage_not_verified",
        )

    launch_dir = Path(ctx["launch_dir"])
    launch_dir.mkdir(parents=True, exist_ok=True)
    binding_path = launch_dir / "freeze_binding.json"

    store = OvernightStore(root=ctx["root"], state_root=ctx["overnight_store_root"])
    run_id = _overnight_run_id(launch)
    when: datetime | None = ctx.get("when")
    load_or_create(store, run_id=run_id, when=when, dry_run=(launch.get("request") or {}).get("mode") == "fixture")

    if not store.has_artifact(run_id, "collect.json"):
        return contract.stage_receipt(
            STAGE,
            status="failed",
            input_sha256=input_sha,
            reason="missing_collect",
        )

    offline, market_state_path = _offline_and_market_state(launch, ctx)
    lineage_fields = _lineage_binding_fields(launch)
    launch_as_of = isoformat(when) if when is not None else None
    cutoff_reason, cutoff_fields = _gate_cutoff_fields(launch, launch_as_of)
    if cutoff_reason:
        return contract.stage_receipt(
            STAGE,
            status="failed",
            input_sha256=input_sha,
            reason=cutoff_reason,
        )
    score_reason, canonical_fields = _gate_canonical_binding_fields(launch, ctx)
    if score_reason:
        return contract.stage_receipt(
            STAGE,
            status="failed",
            input_sha256=input_sha,
            reason=score_reason,
        )
    try:
        _write_collect_with_overlay(store, run_id, launch, launch_dir)
        compute_delta(
            store,
            run_id=run_id,
            stage="pre_trader_delta",
            when=when,
            offline=offline,
            market_state_path=market_state_path,
        )
        _overlay_delta_artifact(store, run_id, "pre_trader_delta.json", launch, launch_dir)

        reuse_open = not (launch.get("rerun") or (launch.get("request") or {}).get("rerun"))
        packet = freeze_snapshot(store, run_id=run_id, when=when, reuse_open=reuse_open)
        _verify_score_payload(packet)
        review_id = packet["review_id"]
        packet_sha256 = packet["packet_sha256"]

        if binding_path.is_file():
            existing_binding = json.loads(binding_path.read_text(encoding="utf-8"))
            if existing_binding.get("launch_id") == launch.get("launch_id"):
                if existing_binding.get("packet_sha256") == packet_sha256:
                    verified = require_snapshot(store, run_id, review_id)
                    if verified.get("packet_sha256") != packet_sha256:
                        return contract.stage_receipt(
                            STAGE,
                            status="failed",
                            input_sha256=input_sha,
                            reason="freeze_verification_failed",
                        )
                    launch["overnight_run_id"] = run_id
                    launch["review_id"] = review_id
                    launch["base_packet_sha256"] = packet_sha256
                    launch["starting_trader_books_sha256"] = verified.get("starting_trader_books_sha256")
                    launch["starting_pm_books_sha256"] = verified.get("starting_pm_books_sha256")
                    return contract.stage_receipt(
                        STAGE,
                        status="succeeded",
                        input_sha256=input_sha,
                        output_sha256=packet_sha256,
                        artifact=str(binding_path),
                        details={
                            "overnight_run_id": run_id,
                            "review_id": review_id,
                            "packet_sha256": packet_sha256,
                            "as_of": launch_as_of or verified.get("as_of"),
                            "starting_trader_books_sha256": verified.get("starting_trader_books_sha256"),
                            "starting_pm_books_sha256": verified.get("starting_pm_books_sha256"),
                            "evidence_boundary": "actual_freeze_timestamp",
                            "legacy_0150_used": False,
                            "idempotent": True,
                            **lineage_fields,
                            **cutoff_fields,
                            **canonical_fields,
                        },
                    )
                return contract.stage_receipt(
                    STAGE,
                    status="failed",
                    input_sha256=input_sha,
                    reason="freeze_hash_conflict",
                )

        verified = require_snapshot(store, run_id, review_id)
        if verified.get("packet_sha256") != packet_sha256:
            return contract.stage_receipt(
                STAGE,
                status="failed",
                input_sha256=input_sha,
                reason="freeze_verification_failed",
            )

        binding = {
            "launch_id": launch["launch_id"],
            "overnight_run_id": run_id,
            "review_id": review_id,
            "packet_sha256": packet_sha256,
            "as_of": launch_as_of or verified.get("as_of"),
            "starting_trader_books_sha256": verified.get("starting_trader_books_sha256"),
            "starting_pm_books_sha256": verified.get("starting_pm_books_sha256"),
            "launcher_id": LAUNCHER_ID,
            "legacy_schedule_id": LEGACY_SCHEDULE_ID,
            "legacy_schedule_id_active": False,
            "evidence_boundary": "actual_freeze_timestamp",
            "legacy_0150_used": False,
            **lineage_fields,
        }
        binding_path.write_text(json.dumps(binding, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        launch["overnight_run_id"] = run_id
        launch["review_id"] = review_id
        launch["base_packet_sha256"] = packet_sha256
        launch["starting_trader_books_sha256"] = verified.get("starting_trader_books_sha256")
        launch["starting_pm_books_sha256"] = verified.get("starting_pm_books_sha256")

        # Canonical history and scores are promoted only after acceptance.
        # Freeze keeps the recomputed state inside the launch lineage.

        return contract.stage_receipt(
            STAGE,
            status="succeeded",
            input_sha256=input_sha,
            output_sha256=packet_sha256,
            artifact=str(binding_path),
            details={
                "overnight_run_id": run_id,
                "review_id": review_id,
                "packet_sha256": packet_sha256,
                "as_of": launch_as_of or verified.get("as_of"),
                "starting_trader_books_sha256": verified.get("starting_trader_books_sha256"),
                "starting_pm_books_sha256": verified.get("starting_pm_books_sha256"),
                "evidence_boundary": "actual_freeze_timestamp",
                "legacy_0150_used": False,
                **lineage_fields,
                **cutoff_fields,
                **canonical_fields,
            },
        )
    except ScoreConflict as exc:
        return contract.stage_receipt(
            STAGE,
            status="failed",
            input_sha256=input_sha,
            reason=str(exc),
        )
    except (EvidenceBoundaryError, SchemaError, OvernightError) as exc:
        return contract.stage_receipt(
            STAGE,
            status="failed",
            input_sha256=input_sha,
            reason=str(exc),
        )
