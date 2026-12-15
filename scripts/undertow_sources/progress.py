"""Persist successful source checks inside a published history manifest."""

from datetime import date, datetime, timezone
import json
from pathlib import Path
from threading import Lock
from zoneinfo import ZoneInfo

from scripts.undertow_sources import fetch

NY = ZoneInfo("America/New_York")


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Refresh:
    def __init__(self, path, cadence, groups, *, today=None):
        self.path = Path(path)
        self.today = today or datetime.now(NY).date()
        self.lock = Lock()
        old = json.loads(self.path.read_text()) if self.path.is_file() else {}
        self.completed = old.get("completed", {})
        # Keep the previous coverage to preserve paths in the cumulative archive
        # if the process is killed before it produces a new coverage report.
        self.data = {
            "started": now(), "finished": now(), "cadence": cadence,
            "groups": sorted(groups), "status": "partial", "interrupted": True,
            "attempt": old.get("attempt", 1), "results": dict(old.get("results", {})),
            "completed": self.completed,
        }
        self.save()

    def save(self):
        results = self.data["results"]
        if self.data["interrupted"]:
            results["collector"] = "partial: collection has not completed"
        self.data["checked"] = len(results)
        self.data["problems"] = sum(
            v.startswith(("failed", "refused", "partial", "skipped", "deferred")) for v in results.values()
        )
        self.data["finished"] = now()
        fetch.write_json(self.path, self.data)

    def should_run(self, key, *, interval_days=1):
        with self.lock:
            saved = self.completed.get(key)
            return saved is None or (self.today - date.fromisoformat(saved["day"])).days >= interval_days

    def record(self, key, value):
        with self.lock:
            self.completed[key] = {"day": self.today.isoformat(), "value": value}
            if key.startswith("catalog/"):
                self.data["results"].update(value)
            elif key.startswith("regime/"):
                self.data["results"][key] = "ok"
            self.save()

    def run(self, key, fn, *, interval_days=1):
        if not self.should_run(key, interval_days=interval_days):
            with self.lock:
                return self.completed[key]["value"]
        value = fn()
        self.record(key, value)
        return value

    def report(self, results):
        with self.lock:
            self.data["results"].update(results)
            self.save()

    def finish(self, manifest):
        completed = manifest["results"]
        with self.lock:
            retained = {p: "retained" for p in self.data["results"] if (self.path.parent / p).is_file()}
            self.data.update(manifest, interrupted=False, results={**retained, **completed})
            self.save()
