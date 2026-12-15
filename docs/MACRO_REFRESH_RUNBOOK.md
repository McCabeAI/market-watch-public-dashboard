# Refresh macro data between Market Watch runs

In GitHub Actions, open **Macro ingestion** and choose **Run workflow**. Select
`US,CA,AU` for the three countries together, or select an individual country.
Leave the series field empty to check every series in that country. For an
individual release, enter its catalog IDs, for example
`CA.Inflation.headline,CA.Inflation.underlying`.

| Mode | Result |
| --- | --- |
| `offline` | Default. Exercises the pipeline without contacting publishers or editing the checkout. |
| `live-preview` | Checks current publisher data and recomputes the scores in a temporary directory. |
| `live` | Performs the same checks and commits the observations, histories, scores and health records to the selected branch. |

Use `live-preview` on the repair branch before promoting a catch-up. Download
`macro-refresh-report` from the workflow run. Compare each score component's
due, supplied, stored and scored periods in `refresh_report.json`. The report
identifies unverified releases and score merge holds. The score file is what
the refresh calculated with the available observations. A successful workflow
can still report an unavailable release. When a source is unavailable, the
latest validated observation remains in the history.

A local preview uses the same path.

```sh
python -m scripts.macro_ingestion.refresh --mode live-preview --country US,CA,AU \
  --output-dir /tmp/mw-macro-preview
```

Each collector fetches the current publisher vintage. A catch-up fills periods
that the source returns and the canonical score contract accepts. A historical
replay requires archived releases or fixtures for the cutoff being tested.

A live refresh never rewrites a frozen Trader Room packet. It does not run the
Trader Room, deploy Pages or trigger a model call. If the branch advances while
a live refresh is running, Git rejects the stale push. Dispatch again on the
updated branch so the scores are rebuilt from the new base.
