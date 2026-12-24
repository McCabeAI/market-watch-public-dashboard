"""Market Watch timer. The Lambda portion uses only the Python runtime and boto3."""
import json
import os
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

NY = ZoneInfo("America/New_York")
REPO = "McCabeAI/market-watch-public-dashboard"
OWNER = 261998893
WORKFLOW = "launch-market-watch.yml"
JOBS = {"research": "Orchestrate manual launch", "boc": "Re-pull Bank of Canada rates for Undertow"}
HOURS = {"research": 4, "boc": 13}


def github(token, path, body=None):
    request = Request("https://api.github.com" + path, headers={
        "Authorization": "Bearer " + token, "Accept": "application/vnd.github+json",
        "Content-Type": "application/json", "User-Agent": "market-watch-scheduler",
    }, data=None if body is None else json.dumps(body).encode())
    with urlopen(request, timeout=8) as response:
        return json.load(response)


def probe(token):
    if github(token, "/user")["id"] != OWNER:
        raise ValueError("Wrong GitHub account")
    base = "/repos/" + REPO
    if github(token, base + "/actions/workflows/" + WORKFLOW)["state"] != "active":
        raise ValueError("Launch workflow disabled")
    github(token, base + "/issues?per_page=1")
    github(token, base + "/actions/runs?per_page=1")
    return {"read_only": True, "repository": REPO}


def slot(scheduled, now):
    when = datetime.fromisoformat(scheduled.replace("Z", "+00:00"))
    if when.tzinfo is None or not timedelta(0) <= now - when < timedelta(minutes=4):
        raise ValueError("Expired or invalid schedule")
    local = when.astimezone(NY)
    kind = next((k for k, hour in HOURS.items() if local.hour == hour), None)
    if not kind or local.minute not in (0, 5) or (kind == "boc" and local.weekday() >= 5):
        raise ValueError("Unexpected schedule")
    return kind, local.date().isoformat(), local.minute == 5


def run_state(api, kind, day):
    midnight = datetime.fromisoformat(day).replace(tzinfo=NY).astimezone(timezone.utc)
    titles = {f"[mw-{kind}] {day}"}
    if kind == "research":
        titles.update({f"[launch-market-watch] {day}", f"[launch-market-watch] {day} rerun"})
    params = dict(branch="main", event="issues", created=">=" + midnight.strftime("%Y-%m-%dT%H:%M:%SZ"),
                  per_page=100)
    queued = False
    for page in range(1, 11):
        query = urlencode(dict(params, page=page))
        runs = api(f"/actions/workflows/{WORKFLOW}/runs?{query}")["workflow_runs"]
        for run in runs:
            if run["actor"]["id"] != OWNER or run["display_title"] not in titles:
                continue
            jobs = api(f"/actions/runs/{run['id']}/jobs?per_page=100")["jobs"]
            for job in jobs:
                if job["name"].split(" / ")[-1] != JOBS[kind]:
                    continue
                if job["status"] == "in_progress" or job["conclusion"] == "success":
                    return "started"
                if job["conclusion"] not in (None, "skipped") and job.get("started_at"):
                    return "failed"
            if run["status"] != "completed":
                queued = True
        if len(runs) < 100:
            return "queued" if queued else "missing"
    raise RuntimeError("Run history incomplete")


def dispatch(api, claim, kind, day, check):
    status = run_state(api, kind, day)
    if status == "failed":
        raise RuntimeError("Existing production job failed. Manual review required.")
    if status == "queued" and check:
        raise RuntimeError("Launch pending after five minutes. Suppressing duplicate.")
    if status != "missing":
        return status
    if not claim(f"{kind}/{day}/{'check' if check else 'primary'}"):
        return "duplicate"
    issue = api("/issues", {"title": f"[mw-{kind}] {day}",
                           "body": "Automatic Market Watch schedule. No Trader Room authorization."})
    print(json.dumps({"kind": kind, "day": day, "issue": issue["number"], "retry": check}))
    if check:
        for _ in range(4):
            time.sleep(10)
            if run_state(api, kind, day) == "started":
                return "recovered"
        raise RuntimeError("Backup sent but start still unconfirmed")
    return "sent"


def handler(event, context):
    import boto3
    token = boto3.client("secretsmanager").get_secret_value(SecretId=os.environ["SECRET"])["SecretString"]
    if event == {"probe": True}:
        return probe(token)
    kind, day, check = slot(event["scheduled"], datetime.now(timezone.utc))
    db = boto3.client("dynamodb")

    def claim(key):
        try:
            db.put_item(TableName=os.environ["TABLE"], ConditionExpression="attribute_not_exists(slot_id)",
                        Item={"slot_id": {"S": key}, "expiry": {"N": str(int(time.time()) + 604800)}})
            return True
        except db.exceptions.ConditionalCheckFailedException:
            return False

    def api(path, body=None):
        return github(token, "/repos/" + REPO + path, body)

    result = dispatch(api, claim, kind, day, check)
    print(json.dumps({"kind": kind, "day": day, "check": check, "result": result}))
    return result


# CloudShell installer
from pathlib import Path

STACK = "market-watch-scheduler"
REGION = "us-east-1"


def template():
    resources = {}

    def add(key, resource, **props):
        resources[key] = {"Type": "AWS::" + resource, "Properties": props}
        return {"Ref": key}

    def arn(key):
        return {"Fn::GetAtt": [key, "Arn"]}

    def role(key, service, statements):
        trust = {"Effect": "Allow", "Principal": {"Service": service + ".amazonaws.com"},
                 "Action": "sts:AssumeRole"}
        if service == "scheduler":
            trust["Condition"] = {"StringEquals": {"aws:SourceAccount": {"Ref": "AWS::AccountId"}},
                                  "ArnEquals": {"aws:SourceArn": arn("Group")}}
        policy = {"Version": "2012-10-17", "Statement": [
            {"Effect": "Allow", "Action": actions, "Resource": target} for actions, target in statements]}
        add(key, "IAM::Role", AssumeRolePolicyDocument={"Version": "2012-10-17", "Statement": [trust]},
            Policies=[{"PolicyName": "TimerAccess", "PolicyDocument": policy}])

    secret = add("Token", "SecretsManager::Secret", Description="Market Watch scheduler GitHub token")
    table = add("Slots", "DynamoDB::Table", BillingMode="PAY_PER_REQUEST",
                AttributeDefinitions=[{"AttributeName": "slot_id", "AttributeType": "S"}],
                KeySchema=[{"AttributeName": "slot_id", "KeyType": "HASH"}],
                TimeToLiveSpecification={"AttributeName": "expiry", "Enabled": True})
    add("Logs", "Logs::LogGroup", LogGroupName="/aws/lambda/" + STACK, RetentionInDays=30)
    role("WorkerRole", "lambda", [("secretsmanager:GetSecretValue", secret),
                                  ("dynamodb:PutItem", arn("Slots")),
                                  (["logs:CreateLogStream", "logs:PutLogEvents"], arn("Logs"))])
    source = Path(__file__).read_text().split("# CloudShell installer")[0]
    worker = add("Worker", "Lambda::Function", FunctionName=STACK, Role=arn("WorkerRole"),
                 Code={"ZipFile": source}, Handler="index.handler", Runtime="python3.12", Timeout=120,
                 Environment={"Variables": {"SECRET": secret, "TABLE": table}})
    add("Async", "Lambda::EventInvokeConfig", FunctionName=worker, Qualifier="$LATEST",
        MaximumEventAgeInSeconds=120, MaximumRetryAttempts=0)
    group = add("Group", "Scheduler::ScheduleGroup", Name=STACK)
    role("TimerRole", "scheduler", [("lambda:InvokeFunction", arn("Worker"))])
    for kind, hour in HOURS.items():
        for minute in [0, 5]:
            key = kind.title() + ("Check" if minute else "Start")
            days = "? * MON-FRI" if kind == "boc" else "* * ?"
            add(key, "Scheduler::Schedule", Name=STACK + "-" + key, GroupName=group,
                State={"Ref": "State"}, ScheduleExpression=f"cron({minute} {hour} {days} *)",
                ScheduleExpressionTimezone="America/New_York", FlexibleTimeWindow={"Mode": "OFF"},
                Target={"Arn": arn("Worker"), "RoleArn": arn("TimerRole"),
                        "Input": '{"scheduled":"<aws.scheduler.scheduled-time>"}',
                        "RetryPolicy": {"MaximumEventAgeInSeconds": 120, "MaximumRetryAttempts": 2}})
    for metric in ["Errors", "Throttles"]:
        add(metric, "CloudWatch::Alarm", Namespace="AWS/Lambda", MetricName=metric, Statistic="Sum",
            ComparisonOperator="GreaterThanOrEqualToThreshold", Threshold=1, EvaluationPeriods=1,
            Period=300, TreatMissingData="notBreaching", Dimensions=[{"Name": "FunctionName", "Value": worker}])
    return {"Parameters": {"State": {"Type": "String", "Default": "DISABLED",
                                    "AllowedValues": ["ENABLED", "DISABLED"]}},
            "Resources": resources, "Outputs": {"Secret": {"Value": secret}}}


def install():
    import getpass
    import subprocess
    import tempfile
    import boto3
    aws = boto3.Session(region_name=REGION)
    print("AWS account", aws.client("sts").get_caller_identity()["Account"], REGION)
    token = getpass.getpass("Fine-grained GitHub token (hidden): ").strip()
    if not token.startswith("github_pat_"):
        raise SystemExit("Expected a fine-grained token")
    print(probe(token))
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "stack.json"
        config = template()
        path.write_text(json.dumps(config))

        def deploy(state):
            subprocess.run(["aws", "cloudformation", "deploy", "--region", REGION, "--stack-name", STACK,
                            "--template-file", str(path), "--capabilities", "CAPABILITY_IAM",
                            "--parameter-overrides", "State=" + state, "--no-fail-on-empty-changeset"], check=True)

        deploy("DISABLED")
        stack = aws.client("cloudformation").describe_stacks(StackName=STACK)["Stacks"][0]
        secret = next(x["OutputValue"] for x in stack["Outputs"] if x["OutputKey"] == "Secret")
        aws.client("secretsmanager").put_secret_value(SecretId=secret, SecretString=token)
        response = aws.client("lambda").invoke(FunctionName=STACK, Payload=b'{"probe":true}')
        if response.get("FunctionError") or json.load(response["Payload"]).get("read_only") is not True:
            raise SystemExit("Lambda read-only probe failed. Schedules remain disabled.")
        deploy("ENABLED")
        client = aws.client("scheduler")
        for resource in config["Resources"].values():
            if resource["Type"] != "AWS::Scheduler::Schedule":
                continue
            expected = resource["Properties"]
            actual = client.get_schedule(GroupName=STACK, Name=expected["Name"])
            if (actual["State"] != "ENABLED" or actual["FlexibleTimeWindow"]["Mode"] != "OFF"
                    or any(actual[k] != expected[k] for k in ("ScheduleExpression", "ScheduleExpressionTimezone"))):
                raise SystemExit("Schedule read-back mismatch: " + expected["Name"])
            print(actual["Name"], actual["ScheduleExpression"], actual["ScheduleExpressionTimezone"])
        print("Four schedules enabled. No production launch was requested by this installer.")


if __name__ == "__main__":
    import sys
    if sys.argv[1:] == ["--template"]:
        print(json.dumps(template(), indent=2))
    elif sys.argv[1:] == ["--install"]:
        install()
    else:
        raise SystemExit("Choose --template or --install")
