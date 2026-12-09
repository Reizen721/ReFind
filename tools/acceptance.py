"""Exercise the installed ReFind application in a fresh, isolated demo service."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import random
import socket
import subprocess
import sys
import tempfile
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, Request, build_opener


ROOT = Path(__file__).resolve().parents[1]
ZONES = ("left", "center", "right")
OBJECTS = ("keys", "glasses", "adapter")
EVIDENCE_FIELDS = ("evidence_url", "captured_at", "source", "frame_id", "scene_version", "calibration_version")


def check(condition, message):
    if not condition:
        raise AssertionError(message)


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def millis(start):
    return round((time.monotonic() - start) * 1000, 1)


class Client:
    def __init__(self, port, timeout):
        self.base = f"http://127.0.0.1:{port}"
        self.opener = build_opener(ProxyHandler({}))
        self.timeout = timeout

    def request(self, path, payload=None, raw=False):
        parsed = urlsplit(path)
        check(not parsed.netloc and not parsed.scheme and path.startswith("/"), f"Unexpected URL: {path!r}")
        body = None if payload is None else json.dumps(payload).encode("utf-8")
        req = Request(self.base + path, data=body, headers={"Content-Type": "application/json"})
        try:
            with self.opener.open(req, timeout=self.timeout) as response:
                data = response.read()
        except HTTPError as exc:
            raise RuntimeError(f"{path}: HTTP {exc.code}, {exc.read(600).decode('utf-8', 'replace')}") from None
        return data if raw else json.loads(data)

    def await_observation(self, expected, previous_url=None):
        """Wait for the autonomous observer; this method never requests inference."""
        end = time.monotonic() + self.timeout
        last = {}
        while time.monotonic() < end:
            timeline = self.request("/api/timeline")
            if timeline:
                frame = timeline[0]
                rows = {r["item_id"]: r for r in frame["observations"]}
                last = {k: (r["status"], r.get("zone")) for k, r in rows.items()}
                if frame["evidence_url"] != previous_url and all(last.get(k) == v for k, v in expected.items()):
                    return frame
            time.sleep(0.12)
        raise AssertionError(f"Automatic observation timed out; wanted {expected!r}, latest: {last!r}")


@contextmanager
def launch(workspace, timeout):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    env = {key: value for key, value in os.environ.items() if not key.startswith("REFIND_")}
    env.pop("DEEPSEEK_API_KEY", None)
    env.update(REFIND_SOURCE="demo", REFIND_MODEL_MODE="demo", REFIND_ACTUATOR="sim",
               REFIND_DATA_DIR=str(workspace / "data"), PYTHONUNBUFFERED="1")
    # An existing working profile might name a real device. Supply our own empty
    # configuration file as well as explicit demo mode overrides.
    profile = workspace / "acceptance.toml"
    profile.write_text("", encoding="utf-8")
    env["REFIND_CONFIG"] = str(profile)
    log_path = workspace / "service.log"
    with log_path.open("w", encoding="utf-8") as log:
        child = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "refind.app:app", "--host", "127.0.0.1",
             "--port", str(port), "--log-level", "warning", "--no-access-log"],
            cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT,
        )
        try:
            client = Client(port, timeout)
            end = time.monotonic() + timeout
            while time.monotonic() < end:
                if child.poll() is not None:
                    raise RuntimeError(f"Isolated service exited ({child.returncode})")
                try:
                    status = client.request("/api/status")
                    break
                except (URLError, ConnectionError, TimeoutError):
                    time.sleep(0.15)
            else:
                raise RuntimeError("Isolated service startup timed out")
            modes = (status.get("source"), status.get("model_mode"), status.get("actuator_mode"))
            check(modes == ("demo", "demo", "sim"), f"Aborted before scene mutation: {modes}")
            yield client
        finally:
            if child.poll() is None:
                child.terminate()
                try:
                    child.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait(timeout=5)


class Exercise:
    def __init__(self, client, report, evidence_dir=None):
        self.client = client
        self.report = report
        self.evidence_dir = evidence_dir
        self.row = None
        self.items = {it["id"]: it for it in client.request("/api/items")}
        check(all(k in self.items for k in (*OBJECTS, "wallet")), "Missing demo seed objects")
        if evidence_dir:
            evidence_dir.mkdir(parents=True, exist_ok=True)
            report["adapter_reference_files"] = []
            for index, url in enumerate(self.items["adapter"]["photos"]):
                filename = f"adapter-reference-{index + 1}.jpg"
                (evidence_dir / filename).write_bytes(client.request(url, raw=True))
                report["adapter_reference_files"].append(filename)

    def save_evidence(self, url):
        blob = self.client.request(url, raw=True)
        check(len(blob) > 100 and blob[:2] == b"\xff\xd8", "Evidence is unreadable as JPEG")
        digest = hashlib.sha256(blob).hexdigest()
        result = {"sha256": digest}
        if self.evidence_dir:
            name = f"{digest[:20]}.jpg"
            (self.evidence_dir / name).write_bytes(blob)
            result["file"] = name
        return result

    def case(self, label, procedure, *args):
        self.row = {"case": label, "started_at": utc_now(), "queries": []}
        self.report["cases"].append(self.row)
        start = time.monotonic()
        try:
            procedure(*args)
            self.row["passed"] = True
        except (AssertionError, RuntimeError, ValueError, KeyError, TypeError, OSError) as exc:
            self.row.update(passed=False, error=str(exc))
        self.row["elapsed_ms"] = millis(start)
        flag = "PASS" if self.row["passed"] else "FAIL"
        print(f"{flag}  {label} ({self.row['elapsed_ms']} ms) {self.row.get('error', '')}", flush=True)

    def arrange(self, positions, expected):
        current = self.client.request("/api/timeline")
        previous_url = current[0]["evidence_url"] if current else None
        self.row["positions"] = positions
        self.client.request("/api/demo/scene", {"positions": positions})
        start = time.monotonic()
        # A scene can coincide with the initial seed. Its existing observation
        # is valid when its rows match; changed layouts necessarily need a new frame.
        before = {}
        if current:
            before = {r["item_id"]: (r["status"], r.get("zone")) for r in current[0]["observations"]}
        changed = any(before.get(key) != value for key, value in expected.items())
        frame = self.client.await_observation(expected, previous_url if changed else None)
        self.row["automatic_update_wait_ms"] = millis(start)
        self.row["observed"] = {k: frame.get(k) for k in (*EVIDENCE_FIELDS, "latency_ms", "observations")}
        self.row["observed"].update(self.save_evidence(frame["evidence_url"]))
        return frame

    def query(self, text, state, item_id, zone=None, endpoint="/api/query", point=False):
        start = time.monotonic()
        reply = self.client.request(endpoint, {"text": text})
        evidence = reply.get("evidence") or {}
        action = reply.get("action") or {}
        record = {"text": text, "endpoint": endpoint, "expected": [state, item_id, zone],
                  "http_ms": millis(start), "state": reply.get("state"), "zone": reply.get("zone"),
                  "item_id": (reply.get("item") or {}).get("id"), "action": action,
                  "message": reply.get("message"), "evidence": {k: evidence.get(k) for k in EVIDENCE_FIELDS}}
        self.row["queries"].append(record)
        check(record["state"] == state, f"{text}: expected {state}, got {record['state']}: {record['message']}")
        if item_id is not None:
            check(record["item_id"] == item_id, f"Wrong matched item: {record['item_id']}")
        check(record["zone"] == zone, f"Wrong zone: {record['zone']} (expected {zone})")
        if point:
            check(action.get("ok") and action.get("command_id") is not None, f"Missing successful simulated ACK: {action}")
            check(action.get("zone") == zone, f"Commanded zone {action.get('zone')} differs from {zone}")
            angles = self.client.request("/api/calibration")["angles"]
            check(float(action["angle"]) == float(angles[zone]), "Commanded angle does not match calibration")
        elif state in ("none", "uncertain"):
            check(not action.get("ok") or action.get("zone") == "idle", f"Unexpected point: {action}")
        if state in ("current", "history"):
            check(all(evidence.get(k) is not None for k in EVIDENCE_FIELDS), f"Incomplete evidence: {evidence}")
            check(evidence["source"] == "demo", f"Unexpected evidence source: {evidence['source']}")
            check(evidence["evidence_url"].startswith("/media/"), "Unexpected evidence URL")
            record["evidence"].update(self.save_evidence(evidence["evidence_url"]))
            records = self.client.request("/api/timeline")
            match = next((r for r in records if r["evidence_url"] == evidence["evidence_url"]), None)
            check(match and all(match.get(k) == evidence[k] for k in EVIDENCE_FIELDS), "Query/timeline metadata mismatch")
            check(any(r["item_id"] == item_id and r["status"] == "visible" and r["zone"] == zone
                      for r in match["observations"]), "Evidence frame does not contain the confirmed item/zone")
        return record

    def placement(self, positions):
        self.arrange(positions, {key: ("visible", zone) for key, zone in positions.items()})
        for key, zone in positions.items():
            name = self.items[key]["name"]
            text = "接显示器的那个呢？" if key == "adapter" else f"我的{name}在哪里？"
            self.query(text, "current", key, zone, point=True)

    def hide(self, prior):
        frame = self.arrange({"adapter": "hidden"}, {"adapter": ("absent", None)})
        direction = self.query("接显示器的那个呢？", "history", "adapter", prior, point=True)
        answer = self.query("最后一次看到转接头是什么时候？", "history", "adapter", prior)
        check(direction["evidence"] == answer["evidence"], "An unchanged occlusion altered the stored positive evidence")
        check(answer["evidence"]["evidence_url"] != frame["evidence_url"], "Hidden photo was used as positive evidence")
        old = datetime.fromisoformat(answer["evidence"]["captured_at"].replace("Z", "+00:00"))
        new = datetime.fromisoformat(frame["captured_at"].replace("Z", "+00:00"))
        check(old < new, "Last-seen timestamp is newer than the occlusion")

    def recover(self, zone):
        # Lift the cover and relocate to the now-free zone to avoid overlap.
        positions = {k: "hidden" for k in ("keys", "glasses")}
        positions["adapter"] = zone
        self.arrange(positions, {"adapter": ("visible", zone)})
        self.query("接显示器的那个呢？", "current", "adapter", zone, "/api/recheck", point=True)

    def uncertain(self):
        self.arrange({"adapter": "duplicate"}, {"adapter": ("uncertain", None)})
        self.query("接显示器的那个呢？", "uncertain", "adapter")

    def finish(self):
        reply = self.client.request("/api/found", {})
        self.row["response"] = reply
        check(isinstance(reply.get("message"), str) and reply["message"].strip(), "No search completion message")

    def run(self, seed):
        # Three cyclic shifts of a seeded permutation put each object in each
        # zone exactly once. No two visible items occupy the same zone.
        zones = list(ZONES)
        random.Random(seed).shuffle(zones)
        for index in range(3):
            positions = {key: zones[(index + i) % 3] for i, key in enumerate(OBJECTS)}
            self.case(f"placement-{index + 1}", self.placement, positions)
        self.case("last-seen-under-cover", self.hide, positions["adapter"])
        next_zone = next(zone for zone in ZONES if zone != positions["adapter"])
        self.case("uncover-and-recheck", self.recover, next_zone)
        self.case("duplicate-visible-object", self.uncertain)
        self.case("registered-never-seen", self.query, "我的钱包在哪里？", "none", "wallet")
        self.case("found", self.finish)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--report", type=Path, help="Optional JSON result path")
    parser.add_argument("--evidence-dir", type=Path, help="Optional directory for the synthetic evidence JPEGs")
    parser.add_argument("--seed", type=int, default=27)
    parser.add_argument("--timeout", type=float, default=25,
                        help="Seconds allowed for startup, an API request, or a stable observation")
    args = parser.parse_args()
    if args.timeout <= 0:
        parser.error("--timeout must be positive")
    report = {"run": "synthetic desktop / local pixel recognition / simulated actuator",
              "started_at": utc_now(), "seed": args.seed, "cases": []}
    with tempfile.TemporaryDirectory(prefix="refind-acceptance-") as temp:
        path = Path(temp)
        try:
            with launch(path, args.timeout) as client:
                Exercise(client, report, args.evidence_dir).run(args.seed)
        except (AssertionError, RuntimeError, ValueError, OSError, KeyError) as exc:
            report["startup_or_run_error"] = str(exc)
        report["passed"] = (bool(report["cases"]) and all(r["passed"] for r in report["cases"])
                            and "startup_or_run_error" not in report)
        if not report["passed"] and (path / "service.log").exists():
            report["service_log_tail"] = (path / "service.log").read_text(encoding="utf-8", errors="replace")[-2500:]
            print(report.get("startup_or_run_error", ""), report["service_log_tail"], file=sys.stderr)
    report["finished_at"] = utc_now()
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    total = len(report["cases"])
    print(f"Result: {sum(bool(r['passed']) for r in report['cases'])}/{total} cases passed (software demo only).")
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
