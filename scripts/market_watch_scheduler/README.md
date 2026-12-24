# Market Watch clock

GitHub Actions runs the clock using its built-in job token. No external scheduler, personal access token or new repository secret is needed.

| New York target | Days | Work |
|---|---|---|
| 4 AM | Daily | Collect the full data set, refresh Undertow history, publish research and stop before ACP delegation |
| 1 PM | Weekdays | Update and verify the Bank of Canada daily history, including the existing Friday curve refresh |

The clock requests a runner at 17 minutes past each hour from midnight through 4 AM and from 9 AM through 1 PM. Only one runner waits per window. GitHub can coalesce pending attempts. The wait stays outside the production lock. A late runner can catch up before noon for research or before 9 PM for rates. Times follow America/New_York through DST. GitHub can delay or drop scheduled events, so these are targets.

The first runner dispatches on main and checks the actual collection job five minutes later. A missing dispatch gets one backup and another check. Queued or failed jobs raise a clock error without another dispatch. A recorded launch or verified afternoon archive prevents duplicate collection. A start check does not verify completion or data freshness.

Review [the clock](https://github.com/McCabeAI/market-watch-public-dashboard/actions/workflows/market-watch-clock.yml) and the separate production jobs. To pause both clocks, disable only the clock workflow. Existing human issue launches and manual Canadian refreshes remain available. Explicit same-day reruns and Trader Room still require separate authorization.
