# Market Watch external timer

The GitHub changes alone do not switch on AWS. This stack runs in us-east-1. It uses New York local time through daylight saving transitions. The targets are signal times. A GitHub runner may start later.

| NY time | Days | Work |
|---|---|---|
| 04:00 | Daily | Market Watch collection, Undertow history and public research |
| 04:05 | Daily | Verify the launch job and send one backup if missing |
| 13:00 | Mon–Fri | Bank of Canada history only |
| 13:05 | Mon–Fri | Verify the rates job and send one backup if missing |

The scheduler opens ordinary visible issues with dedicated titles under the GitHub token owner. The owner must be the approved GitHub account (ID 261998893). The guard verifies both actor IDs, repository write access and today's NY date. Body options are ignored. The morning uses the canonical data store and stops before writing any ACP delegation. Trader Room remains manual. A new same-day full launch requires an explicitly authorized manual rerun.

## Enable or rotate

1. Sign into GitHub as the approved account. [Create a fine-grained token](https://github.com/settings/personal-access-tokens/new?name=Market+Watch+Scheduler&target_name=McCabeAI&issues=write&actions=read). Select McCabeAI as resource owner and **Only select repositories**, then select only **market-watch-public-dashboard**. Grant Issues read and write, Actions read-only and the automatic Metadata read. Leave other permissions off. Record the expiration and renew before it. Complete organization approval if required.
2. Open [AWS CloudShell](https://us-east-1.console.aws.amazon.com/cloudshell/home?region=us-east-1) in the intended account. Use an identity allowed to deploy the stack with CloudFormation, create and pass the two scoped IAM roles, manage Lambda, EventBridge Scheduler, DynamoDB, Secrets Manager, CloudWatch logs and alarms, write the secret and invoke the probe. Review the installer before use. The stack creates billable AWS resources.
3. Run this command after merge. The checksum ties installation to this reviewed version. Enter the token only at the hidden prompt in CloudShell. Never put it in a command, issue or chat.

```bash
curl -fsSL https://raw.githubusercontent.com/McCabeAI/market-watch-public-dashboard/main/scripts/market_watch_scheduler/aws.py -o mw-timer.py &&
echo '713f2ec875d60116044c0cb38182b40d8609802f702b62d5f37fce0dc7d7e37f  mw-timer.py' | sha256sum -c - &&
python3 mw-timer.py --install
```

The installer probes GitHub reads, deploys disabled schedules, stores the token in Secrets Manager, invokes the Lambda read-only probe, enables the timers and reads all four back. It never tests issue creation in production. Verify the first scheduled issue and the actual collection job in [Actions](https://github.com/McCabeAI/market-watch-public-dashboard/actions/workflows/launch-market-watch.yml). A successful read probe alone cannot prove Issues write access.

## Operations

* [Timer group](https://us-east-1.console.aws.amazon.com/scheduler/home?region=us-east-1#schedule-groups/market-watch-scheduler) and [Lambda logs](https://us-east-1.console.aws.amazon.com/cloudwatch/home?region=us-east-1#logsV2:log-groups/log-group/%2Faws%2Flambda%2Fmarket-watch-scheduler). CloudWatch alarms track function errors and throttles. They have no email or SMS destination. A queued job at five minutes, an already failed job or unconfirmed backup raises an error. Check GitHub for completion and data freshness independently.
* Duplicate delivery is limited by DynamoDB claims, the shared GitHub concurrency group and a fresh read of the main launch index or verified afternoon archive. The old GitHub afternoon timer remains as a fallback. The BoC manual dispatch can explicitly refresh again. Leave other existing launch mechanisms in place until both AWS paths are verified, then retire redundant clocks.
* To pause, update the market-watch-scheduler CloudFormation stack with State set to DISABLED. To uninstall, delete the stack and revoke the dedicated token. The stack owns its secret, logs and duplicate keys. Deleting the stack also removes those resources.
* Offline verification uses `python3 -m unittest tests.test_market_watch_scheduler` and `python3 scripts/market_watch_scheduler/aws.py --template > /tmp/mw.json && cfn-lint /tmp/mw.json`.
