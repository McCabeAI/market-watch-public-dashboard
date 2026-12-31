# Market Watch clock

GitHub Actions runs the clock using its built-in job token. No external scheduler, personal access token or new repository secret is needed.

| New York target | Days | Work |
|---|---|---|
| 4 AM | Daily | Collect the full data set, refresh Undertow history, publish research and stop before ACP delegation |
| 1 PM | Weekdays | Update and verify the Bank of Canada daily history, including the existing Friday curve refresh |

The clock requests a runner at 17 minutes past each hour from midnight through 4 AM and at 8, 9 and 11 AM, 1 PM and 4 PM on weekdays. Only one runner waits per window. GitHub can coalesce pending attempts. The wait stays outside the production lock. A late runner can catch up before noon for research or before 9 PM for rates. Times follow America/New_York through DST. GitHub can delay or drop scheduled events, so these are targets.

The first runner dispatches on main and checks the actual collection job five minutes later. A missing dispatch gets one backup and another check. Queued or failed jobs never cause another dispatch. A recorded launch or verified afternoon archive prevents duplicate collection. The morning check only confirms a start. For Canada the clock waits up to 16 more minutes for the existing job and checks its upload and a nonempty, unexpired daily artifact. The collector requires both benchmark tenors for the expected session. A duplicate can stop after verifying an existing same-day delivery. The last scheduled wake-up is a catch-up for a missing dispatch, not a retry of a failed collection.

Review [the clock](https://github.com/McCabeAI/market-watch-public-dashboard/actions/workflows/market-watch-clock.yml) and the separate production jobs. To pause both clocks, disable only the clock workflow. Existing human issue launches and manual Canadian refreshes remain available. Explicit same-day reruns and Trader Room still require separate authorization.
