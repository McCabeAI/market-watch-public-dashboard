"""Inject the shared Country Detail renderer into the static dashboard HTML.

Reads the projection, temperature score state, and country registry. Does not
rewrite score files and does not import trader, PM, or freeze modules.
"""

from __future__ import annotations

import argparse
import html
import json
import os
import sys
from pathlib import Path

from datetime import date, datetime
from zoneinfo import ZoneInfo

from scripts.country_detail.attention import evaluate_projection
from scripts.country_detail.persistence import load_snapshot, save_snapshot
from scripts.country_detail.indicator import score_windows
from scripts.country_detail.policy import COUNTRY_CODES
from scripts.country_detail.policy_rate import rewrite_policy_transmission
from scripts.policy_state import load_policy_state
from scripts.country_detail.projection import build_projection
from scripts.country_detail.render import (
    _preview_fixtures,
    _preview_script,
    country_detail_css,
    evidence_filter_script,
    render_country_detail,
)
from scripts.country_registry import dashboard_keys, load_country_registry, stale_after_days
from scripts.market_watch_launch.publication_issues import record_diagnostic
from scripts.overnight.errors import SchemaError
from scripts.overnight.publish import load_assembled
from scripts.overnight.store import OvernightStore
from scripts.country_detail.temperature_history_panel import temperature_chart_script
from scripts.temperature_level import load_calibration, load_history, load_state
from scripts.temperature_trends import (
    country_names,
    country_points,
    load_paths,
    provenance_note,
)

ROOT = Path(__file__).resolve().parents[1]
SCORES_PATH = ROOT / "data" / "temperature_scores.json"
REGISTRY_PATH = ROOT / "data" / "country_registry.json"
REVIEW_PATH = ROOT / "tests" / "fixtures" / "country_detail" / "review.html"
_CSS_MARKER = "Country Detail — mobile-first"
_FILTER_MARKER = "country-detail-evidence-filter"
_CHART_MARKER = "temperature-history-chart"
_TEMP_INPUTS = '<div class="temp-inputs"'


def _registry(root: Path):
    path = root / "data" / "country_registry.json"
    if path.is_file():
        return load_country_registry(path)
    return load_country_registry(REGISTRY_PATH)


def _scores_path(root: Path) -> Path:
    path = root / "data" / "temperature_scores.json"
    if path.is_file():
        return path
    return SCORES_PATH


def _ny_today() -> str:
    """Calendar day in America/New_York for the dashboard card clock."""
    return datetime.now(ZoneInfo("America/New_York")).date().isoformat()


def _published_release_checks(root: Path) -> list[dict]:
    try:
        dataset = load_assembled(OvernightStore(root=root))
    except (OSError, ValueError, SchemaError):
        return []
    macro = ((dataset or {}).get("core") or {}).get("macro_hard") or {}
    return [
        row for row in macro.get("components") or []
        if isinstance(row, dict) and row.get("role") == "scored" and row.get("release_verification")
    ]


def load_country_detail_context(
    root: Path | None = None,
    *,
    observations_dir: Path | None = None,
    snapshot_path: Path | None = None,
    publication_as_of: str | None = None,
    persist_snapshot: bool = False,
) -> dict:
    """Read-only projection, attention, and stored score state.

    Card age uses ``publication_as_of`` when given, otherwise today's New York
    calendar day. It does not use the newest retrieval timestamp. Rendering is
    read-only; only an explicit data-commit step can persist the snapshot.
    """
    root = root or ROOT
    if publication_as_of is None:
        publication_as_of = _ny_today()
    snapshot_file = snapshot_path or (root / "data" / "country_detail" / "attention_snapshot.json")
    prior = load_snapshot(snapshot_file) if snapshot_file.is_file() else None
    projection = build_projection(root, observations_dir=observations_dir)
    registry = _registry(root)
    attention = evaluate_projection(
        projection,
        stale_after_days=stale_after_days(registry),
        prior=prior,
        publication_as_of=publication_as_of,
    )
    if persist_snapshot:
        members: list[dict] = []
        for country_payload in attention.get("countries", {}).values():
            members.extend(country_payload.get("members") or [])
        save_snapshot(snapshot_file, {"members": members})
    scores = load_state(_scores_path(root))
    return {
        "projection": projection,
        "attention": attention,
        "scores": scores,
        "release_checks": _published_release_checks(root),
        "score_windows": _score_windows(root, scores),
    }


def _score_windows(root: Path, scores: dict) -> dict:
    calibration_path = root / "data" / "temperature_calibration.json"
    history_dir = root / "data" / "temperature_history"
    if not calibration_path.is_file() or not history_dir.is_dir():
        return {}
    return score_windows(load_calibration(calibration_path), load_history(history_dir), scores)


def load_policy_meeting_view(root: Path | None = None, calendar: dict | None = None) -> dict:
    """Calendar plus the last canonical price block, for the country-detail fold."""
    import json

    root = root or ROOT
    if calendar is None:
        from scripts.policy_calendar import load_calendar

        calendar = load_calendar(root)
    from scripts.policy_meeting_pricing import load_policy_meeting_prices_for_publication

    prices_path = root / "data" / "policy_meeting_prices.json"
    prices = load_policy_meeting_prices_for_publication(prices_path)
    return {"prices": prices, "calendar": calendar}


def load_stir_strip_view(root: Path | None) -> dict | None:
    """Optional frozen ZQ/EURIBOR strip. Missing file leaves country pages unchanged."""
    if root is None:
        return None
    path = Path(root) / "data" / "rates" / "futures_basis_latest.json"
    if not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return payload if isinstance(payload, dict) else None


def _embedded_snapshots(paths_doc: dict | None) -> dict | None:
    rows = paths_doc.get("published_snapshots") if isinstance(paths_doc, dict) else None
    if isinstance(rows, list) and rows:
        return {"snapshots": rows}
    return None


def _temperature_view_for_country(
    paths_doc: dict | None,
    snapshots: dict | None,
    names: dict[str, str],
    code: str,
) -> dict | None:
    if not paths_doc:
        return None
    return {
        "country": code,
        "name": names.get(code, code),
        "points": country_points(paths_doc, code),
        "provenance_note": provenance_note(paths_doc, snapshots),
    }


def render_dashboard_sections(
    root: Path | None = None,
    context: dict | None = None,
    *,
    observations_dir: Path | None = None,
    policy_meetings: dict | None = None,
    errors: dict[str, str] | None = None,
) -> dict[str, str]:
    """Render every economy. With ``errors``, a failed economy renders empty and its error is kept."""
    ctx = context or load_country_detail_context(root, observations_dir=observations_dir)
    projection = ctx["projection"]
    attention = ctx["attention"]
    scores = ctx["scores"]
    windows = ctx.get("score_windows") or {}
    meetings = policy_meetings if policy_meetings is not None else load_policy_meeting_view(root)
    stir = load_stir_strip_view(root)
    paths_doc = load_paths(root / "data" / "temperature_history" / "score_paths.json" if root else None)
    snapshots = _embedded_snapshots(paths_doc)
    names = country_names()
    sections: dict[str, str] = {}
    for code in COUNTRY_CODES:
        try:
            sections[code] = render_country_detail(
                code,
                projection["countries"][code],
                attention["countries"][code],
                scores,
                score_windows=windows.get(code),
                policy_meetings=meetings,
                stir_strips=stir,
                temperature_view=_temperature_view_for_country(paths_doc, snapshots, names, code),
                release_checks=ctx.get("release_checks"),
            )
        except Exception as exc:
            if errors is None:
                raise
            errors[code] = f"{type(exc).__name__}: {exc}"
            sections[code] = ""
    return sections


def _inject_css(page: str) -> str:
    style_end = page.find("</style>")
    if style_end < 0:
        raise ValueError("dashboard HTML has no </style> for country detail CSS")
    head = page[:style_end]
    if _CSS_MARKER in head:
        return page
    css = country_detail_css().strip()
    return page[:style_end] + "\n" + css + "\n" + page[style_end:]


def _closing_div(page: str, start: int) -> int:
    """Return the index just after the </div> that closes the div at start."""
    if not page.startswith("<div", start):
        raise ValueError("expected a div tag")
    open_end = page.find(">", start)
    if open_end < 0:
        raise ValueError("unclosed div start tag")
    pos = open_end + 1
    depth = 1
    while depth:
        next_open = page.find("<div", pos)
        next_close = page.find("</div>", pos)
        if next_close < 0:
            raise ValueError("unbalanced div while matching temp-inputs")
        if next_open != -1 and next_open < next_close:
            depth += 1
            pos = next_open + 4
        else:
            depth -= 1
            pos = next_close + len("</div>")
    return pos


def _country_bounds(page: str, key: str, keys: list[str]) -> tuple[int, int]:
    anchor = f'<div class="cdetail {key}">'
    start = page.find(anchor)
    if start < 0:
        raise ValueError(f"missing cdetail block for {key}")
    later = []
    for other in keys:
        idx = page.find(f'<div class="cdetail {other}">', start + len(anchor))
        if idx != -1:
            later.append(idx)
    end = min(later) if later else len(page)
    return start, end


def _split_country_evidence(section: str) -> tuple[str, str]:
    """Keep score content in the lead and lift Remaining Country Evidence out."""
    marker = '<section class="country-evidence"'
    start = section.find(marker)
    if start < 0:
        return section, ""
    end = section.find("</section>", start)
    if end < 0:
        raise ValueError("country evidence section is not closed")
    end += len("</section>")
    return section[:start] + section[end:], section[start:end]


def _append_evidence(block: str, code: str, evidence: str) -> str:
    if not evidence:
        return block
    trailer = (
        f'<section class="country-detail country-detail-evidence" data-country="{html.escape(code)}">'
        f"{evidence}</section>"
    )
    close_at = _closing_div(block, 0) - len("</div>")
    return block[:close_at] + trailer + block[close_at:]


def _inject_filter_script(page: str) -> str:
    scripts: list[str] = []
    if _FILTER_MARKER not in page:
        scripts.append(f"<!-- {_FILTER_MARKER} -->\n<script>\n{evidence_filter_script()}\n</script>\n")
    if _CHART_MARKER not in page:
        scripts.append(f"<!-- {_CHART_MARKER} -->\n<script>\n{temperature_chart_script()}\n</script>\n")
    if not scripts:
        return page
    blob = "".join(scripts)
    idx = page.rfind("</body>")
    if idx < 0:
        return page + blob
    return page[:idx] + blob + page[idx:]


def _inside_archived(page: str, index: int) -> bool:
    opener = page.rfind('<details class="mw-archived"', 0, index)
    if opener < 0:
        return False
    return "</details>" not in page[opener:index]


def _child_divs(fragment: str) -> list[str]:
    parts: list[str] = []
    pos = 0
    while True:
        start = fragment.find("<div", pos)
        if start < 0:
            break
        end = _closing_div(fragment, start)
        parts.append(fragment[start:end])
        pos = end
    return parts


def _fence_country_snapshot(block: str) -> str:
    """Collapse the undated September hero and momentum panel. Leave policy visible."""
    hero = block.find('<div class="panel hero">')
    if hero < 0 or _inside_archived(block, hero):
        return block
    hero_end = _closing_div(block, hero)
    archived = [block[hero:hero_end]]
    tail = hero_end
    policy = ""
    grid = block.find('<div class="detailgrid">', hero_end)
    if grid >= 0 and not block[hero_end:grid].strip():
        grid_end = _closing_div(block, grid)
        inner_start = block.find(">", grid) + 1
        inner = block[inner_start : grid_end - len("</div>")]
        momentum: list[str] = []
        policies: list[str] = []
        for piece in _child_divs(inner):
            if "Policy / Transmission" in piece:
                policies.append(piece)
            else:
                momentum.append(piece)
        archived.extend(momentum)
        policy = "".join(policies)
        tail = grid_end
    summary = (
        "September base-page snapshot — not refreshed; figures may be superseded "
        "by the dated evidence above"
    )
    fenced = (
        '<details class="mw-archived"><summary>'
        + html.escape(summary)
        + "</summary>"
        + "".join(archived)
        + "</details>"
        + policy
    )
    return block[:hero] + fenced + block[tail:]


def _country_unavailable_fragment(code: str) -> str:
    return (
        f'<div class="country-detail country-detail-unavailable" data-country-detail-state="unavailable" '
        f'data-country="{html.escape(code)}" data-component-state="unavailable">'
        "<p>Country detail unavailable for this edition.</p></div>"
    )


def _inject_section(block: str, key: str, section: str) -> str:
    count = block.count(_TEMP_INPUTS)
    if count > 1:
        raise ValueError(f"cdetail {key} has {count} temp-inputs blocks")
    if count == 1:
        start = block.find(_TEMP_INPUTS)
        end = _closing_div(block, start)
        return block[:start] + section + block[end:]
    anchor = f'<div class="cdetail {key}">'
    idx = block.find(anchor)
    if idx < 0:
        raise ValueError(f"cdetail {key} opening tag missing")
    insert_at = idx + len(anchor)
    return block[:insert_at] + section + block[insert_at:]


def apply_country_detail(
    page: str,
    *,
    root: Path | None = None,
    diagnostics: Path | str | None = None,
) -> str:
    """Replace each country's temp-inputs block with a country-detail section."""
    root = root or ROOT
    diag = diagnostics
    if diag is None and os.environ.get("MW_RENDER_DIAGNOSTICS"):
        diag = os.environ.get("MW_RENDER_DIAGNOSTICS")
    registry = _registry(root)
    keys = dashboard_keys(registry)
    page = _inject_css(page)
    present = [
        code
        for code in COUNTRY_CODES
        if f'<div class="cdetail {keys[code]}">' in page
    ]
    if not present:
        raise ValueError("dashboard HTML has no cdetail blocks")
    sections: dict[str, str] = {}
    render_errors: dict[str, str] = {}
    try:
        sections = render_dashboard_sections(root, errors=render_errors)
    except Exception:
        sections = {}
    if len(sections) < len(present):
        ctx = load_country_detail_context(root)
        projection = ctx["projection"]
        attention = ctx["attention"]
        scores = ctx["scores"]
        windows = ctx.get("score_windows") or {}
        meetings = load_policy_meeting_view(root)
        stir = load_stir_strip_view(root)
        paths_doc = load_paths(root / "data" / "temperature_history" / "score_paths.json")
        snapshots = _embedded_snapshots(paths_doc)
        names = country_names()
        for code in present:
            if code in sections:
                continue
            try:
                sections[code] = render_country_detail(
                    code,
                    projection["countries"][code],
                    attention["countries"][code],
                    scores,
                    score_windows=windows.get(code),
                    policy_meetings=meetings,
                    stir_strips=stir,
                    temperature_view=_temperature_view_for_country(paths_doc, snapshots, names, code),
                    release_checks=ctx.get("release_checks"),
                )
            except Exception as exc:
                render_errors[code] = f"{type(exc).__name__}: {exc}"
                sections[code] = ""
    key_list = [keys[code] for code in COUNTRY_CODES]
    bounds = [(code, _country_bounds(page, keys[code], key_list)) for code in present]
    for code, (start, end) in reversed(bounds):
        block = page[start:end]
        section = sections.get(code) or ""
        if not section.strip():
            record_diagnostic(
                "country_detail_render_failed",
                path=diag,
                category="chart",
                severity="warning",
                component="country_detail",
                country=code,
                cause=f"Country detail could not be rendered for {code}.",
                impact="This country's detail drawer shows an unavailable placeholder.",
                detail=render_errors.get(code) or "no rendered section",
            )
            updated = _inject_section(block, keys[code], _country_unavailable_fragment(code))
        else:
            try:
                lead, evidence = _split_country_evidence(section)
                updated = _fence_country_snapshot(
                    _append_evidence(_inject_section(block, keys[code], lead), code, evidence)
                )
            except Exception as exc:
                record_diagnostic(
                    "country_detail_render_failed",
                    path=diag,
                    category="chart",
                    severity="warning",
                    component="country_detail",
                    country=code,
                    cause=f"Country detail could not be rendered for {code}.",
                    impact="This country's detail drawer shows an unavailable placeholder.",
                    detail=f"{type(exc).__name__}: {exc}",
                )
                updated = _inject_section(block, keys[code], _country_unavailable_fragment(code))
        page = page[:start] + updated + page[end:]
    page = _inject_filter_script(page)
    return rewrite_policy_transmission(
        page,
        policy_state=load_policy_state(root),
        as_of=date.today(),
    )


def write_review_html(path: Path | None = None, *, root: Path | None = None) -> str:
    """Write a review document from the real projection plus synthetic panes."""
    root = root or ROOT
    ctx = load_country_detail_context(root)
    sections = render_dashboard_sections(root, ctx)
    fixtures = _preview_fixtures()
    css = country_detail_css()
    as_of = ctx["projection"].get("as_of") or ""

    synthetic_order = (
        ("Populated", "populated"),
        ("Quiet", "quiet"),
        ("Degraded", "degraded"),
    )
    synthetic_html: list[str] = []
    for heading, key in synthetic_order:
        code, proj, att, scores = fixtures[key]
        fragment = render_country_detail(code, proj, att, scores)
        synthetic_html.append(
            f'<div class="review-pane"><h2>{html.escape(heading)} ({html.escape(code)})</h2>{fragment}</div>'
        )

    switcher = "".join(
        f'<label><input type="radio" name="cd-country" value="{code}"'
        f'{" checked" if code == "US" else ""}> {html.escape(code)}</label>'
        for code in COUNTRY_CODES
    )
    panes: list[str] = []
    for code in COUNTRY_CODES:
        active = " is-active" if code == "US" else ""
        panes.append(
            f'<div class="country-pane{active}" data-country-pane="{html.escape(code)}">'
            f"{sections[code]}</div>"
        )

    doc = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Country Detail review</title>
<style>
{css}
</style>
</head>
<body class="cdetail-preview">
<h1>Country Detail review</h1>
<p>Real projection as of {html.escape(str(as_of))}. Synthetic panes below are renderer fixtures, separate from the six live countries.</p>
<h2>Synthetic panes</h2>
{"".join(synthetic_html)}
<h2>Real countries</h2>
<div class="country-switcher">{switcher}</div>
{"".join(panes)}
<script>
{_preview_script()}
</script>
</body>
</html>
"""
    out = path or REVIEW_PATH
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(doc, encoding="utf-8")
    return doc


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Apply Country Detail sections to dashboard HTML")
    parser.add_argument("index_html", type=Path, help="path to index.html")
    args = parser.parse_args(argv)
    path = args.index_html
    try:
        page = path.read_text(encoding="utf-8")
        path.write_text(apply_country_detail(page), encoding="utf-8")
    except ValueError as exc:
        print(f"country detail apply failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
