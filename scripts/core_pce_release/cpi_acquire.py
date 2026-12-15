"""Bounded CPI BLS acquisition with a single missing-id retry."""

from __future__ import annotations

from decimal import Decimal

_QUOTA_REASONS = frozenset({"bls_quota", "ceiling", "bls_throttled", "quota_exhausted"})
_TRANSPORT_REASONS = frozenset({"transport_error", "timeout"})
# One BLS request, registered or not. Smaller than the registered cap of 50 so a
# failed batch can be retried inside the same four-request ceiling.
_REQUEST_CHUNK = 25


def prioritized_cpi_series(registry: dict) -> list[str]:
    verified = list(registry.get("verified") or [])
    sa_usable: list[dict] = []
    sa_reference: list[dict] = []
    context: list[str] = []
    for row in verified:
        if row.get("source_family") == "PPI":
            continue
        if row.get("role") == "cpi_context_only":
            context.append(str(row["series_id"]))
            continue
        if row.get("source_family") != "CPI" or row.get("role") != "pce_component":
            continue
        if row.get("usable_as_pce_rate"):
            sa_usable.append(row)
        elif row.get("bls_seasonal") == "U":
            sa_reference.append(row)

    def _weight(row: dict) -> Decimal:
        try:
            return abs(Decimal(str(row.get("absolute_weight") or "0")))
        except ArithmeticError:
            return Decimal(0)

    sa_usable.sort(key=_weight, reverse=True)
    sa_reference.sort(key=_weight, reverse=True)
    ordered = [str(row["series_id"]) for row in sa_usable]
    ordered.extend(str(row["series_id"]) for row in sa_reference)
    ordered.extend(context)
    return list(dict.fromkeys(ordered))


def _quota_from_fetch(fetched: dict) -> tuple[bool, str | None]:
    if fetched.get("quota_exhausted"):
        return True, fetched.get("quota_reason")
    reasons = {error.get("reason") for error in fetched.get("errors") or []}
    for reason in _QUOTA_REASONS:
        if reason in reasons:
            return True, reason
    return False, fetched.get("quota_reason")


def _series_reasons(fetched: dict) -> dict[str, set[str]]:
    mapping: dict[str, set[str]] = {}
    for error in fetched.get("errors") or []:
        series_id = error.get("series_id")
        if not series_id and error.get("series_ids"):
            for sid in error["series_ids"]:
                mapping.setdefault(str(sid), set()).add(str(error.get("reason") or "unknown"))
            continue
        if series_id:
            mapping.setdefault(str(series_id), set()).add(str(error.get("reason") or "unknown"))
    return mapping


def _classify_ids(
    series_ids: list[str],
    *,
    release: str,
    points: dict,
    series_reasons: dict[str, set[str]],
) -> dict[str, list[str]]:
    unpublished: list[str] = []
    transport: list[str] = []
    missing: list[str] = []
    for series_id in series_ids:
        pmap = points.get(series_id)
        reasons = series_reasons.get(series_id) or set()
        if pmap:
            if release not in pmap and pmap:
                unpublished.append(series_id)
            continue
        if reasons & _TRANSPORT_REASONS or reasons == {"transport_error"}:
            transport.append(series_id)
        elif "series_missing" in reasons:
            missing.append(series_id)
        elif reasons:
            if reasons <= _TRANSPORT_REASONS:
                transport.append(series_id)
            else:
                missing.append(series_id)
        else:
            missing.append(series_id)
    return {
        "unpublished_target": unpublished,
        "transport_or_timeout": transport,
        "series_missing": missing,
    }


def acquire_cpi_release(
    series_ids: list[str],
    *,
    release: str,
    anchor: str,
    fetch,
    timeout: float = 8,
    max_requests: int = 4,
    max_elapsed_seconds: float = 20,
    max_attempts_per_request: int = 1,
) -> dict:
    """One bounded CPI pull. Each chunk is one request; a failed chunk is retried once."""
    ordered = list(dict.fromkeys(series_ids))
    budget_state: dict = {}
    attempts: list[dict] = []
    merged_points: dict[str, dict[str, str]] = {}
    merged_errors: list[dict] = []
    raw_documents: list[dict] = []
    attempted: set[str] = set()
    quota_exhausted = False
    quota_reason: str | None = None
    budget_exhausted = False
    requests_made = 0

    def _run_fetch(requested: list[str]) -> dict:
        try:
            return fetch(
                requested,
                start_year=str(int(anchor[:4]) - (2 if release >= "2026-11" else 1)),
                end_year=release[:4],
                timeout=timeout,
                max_requests=max_requests,
                max_elapsed_seconds=max_elapsed_seconds,
                max_attempts_per_request=max_attempts_per_request,
                budget_state=budget_state,
            )
        except Exception as exc:  # noqa: BLE001 — bounded transport surface
            detail = str(exc)
            budget_state["requests_made"] = int(budget_state.get("requests_made") or 0) + 1
            return {
                "points": {},
                "errors": [
                    {"reason": "transport_error", "series_id": sid, "detail": detail} for sid in requested
                ],
                "requests_made": int(budget_state["requests_made"]),
                "budget_exhausted": False,
                "quota_exhausted": False,
                "raw_documents": [],
            }

    def _absorb(fetched: dict, requested: list[str]) -> None:
        nonlocal quota_exhausted, quota_reason, budget_exhausted, requests_made
        attempted.update(requested)
        merged_points.update(fetched.get("points") or {})
        merged_errors.extend(fetched.get("errors") or [])
        raw_documents.extend(fetched.get("raw_documents") or [])
        q_hit, q_reason = _quota_from_fetch(fetched)
        quota_exhausted = quota_exhausted or q_hit
        if q_reason:
            quota_reason = q_reason
        budget_exhausted = bool(budget_exhausted or fetched.get("budget_exhausted"))
        requests_made = int(fetched.get("requests_made") or requests_made)
        reasons = _series_reasons(fetched)
        outcome = "ok" if fetched.get("points") else "empty"
        if q_hit:
            outcome = "quota"
        elif any(reasons.get(sid, set()) & _TRANSPORT_REASONS for sid in requested):
            outcome = "transport"
        attempts.append(
            {
                "requested_ids": list(requested),
                "requests_made_after": requests_made,
                "outcome": outcome,
                "reason": q_reason,
            }
        )

    def _can_request() -> bool:
        return (
            not quota_exhausted
            and not budget_exhausted
            and requests_made < max_requests
            and quota_reason not in _QUOTA_REASONS
        )

    index = 0
    while index < len(ordered) and _can_request():
        chunk = ordered[index : index + _REQUEST_CHUNK]
        index += len(chunk)
        _absorb(_run_fetch(chunk), chunk)
        failed = [sid for sid in chunk if not merged_points.get(sid)]
        # Do not spend the last slot retrying a sparse batch before
        # the remaining references have had a first attempt.
        remaining = (len(ordered) - index + _REQUEST_CHUNK - 1) // _REQUEST_CHUNK
        if failed and _can_request() and requests_made + remaining < max_requests:
            _absorb(_run_fetch(failed), failed)

    for series_id in ordered:
        if series_id in attempted or merged_points.get(series_id):
            continue
        merged_errors.append({"reason": "budget_exhausted", "series_id": series_id})
        budget_exhausted = True

    all_reasons: dict[str, set[str]] = {}
    for error in merged_errors:
        sid = error.get("series_id")
        if sid:
            all_reasons.setdefault(str(sid), set()).add(str(error.get("reason") or "unknown"))

    classified = _classify_ids(ordered, release=release, points=merged_points, series_reasons=all_reasons)

    return {
        "points": merged_points,
        "errors": merged_errors,
        "requests_made": requests_made,
        "attempts": attempts,
        "unpublished_target": classified["unpublished_target"],
        "transport_or_timeout": classified["transport_or_timeout"],
        "series_missing": classified["series_missing"],
        "budget_exhausted": budget_exhausted,
        "quota_exhausted": quota_exhausted,
        "quota_reason": quota_reason,
        "raw_documents": raw_documents,
    }
