"""M2 の完了条件を、運用コンソールの HTTP の口から通しで確かめる（docs/design.md 15章）。

運用コンソール（`uv run python -m proactive_agent.console`）を動かしたまま、別のターミナルで使う。
送信は、コンソールが Key Vault の秘密で署名して Ingest の公開 URL に POST する経路をそのまま通る。
状態は --state の JSON に残す（窓の外の再送は、10分以上あとの別の実行で行うため）。

  batch    全雛形を1回ずつ送る。署名を壊したものと、窓の内側の再送も送る
  wait     batch で送ったイベントの判断（と wake の run）が出るまで待つ
  late     同じイベントをもう一度送る（窓の外の重複。batch から --min-minutes 以上あとに）
  report   イベントごとの結果を表にして出す
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx

from proactive_agent.console.samples import SAMPLES
from proactive_agent.gateway import event_key_for

IN_WINDOW_RESEND = ("ci-failed", "untriaged-bug")  # 窓の内側で再送するもの
LATE_RESEND = ("ci-failed", "untriaged-bug", "pr-opened")  # 窓の外で再送するもの
# ルールで起こす（run まで見る）
WAKE_RUN_SAMPLES = ("ci-failed", "p0-issue", "dependabot-critical")


def api(client: httpx.Client, method: str, path: str, **kwargs) -> dict | list:
    response = client.request(method, path, **kwargs)
    response.raise_for_status()
    return response.json()


def load(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def save(path: Path, state: dict) -> None:
    path.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


def cmd_batch(client: httpx.Client, args) -> None:
    state: dict = {"started_at": datetime.now(UTC).isoformat(), "sends": [], "samples": {}}
    for sample in SAMPLES:
        t0 = time.monotonic()
        result = api(client, "POST", "/api/send", json={"sample": sample.key})
        result["seconds"] = round(time.monotonic() - t0, 2)
        result["event_key"] = event_key_for("github", result["delivery_id"])
        state["sends"].append(result)
        state["samples"][sample.key] = result["delivery_id"]
        print(
            f"送信 {sample.key}: {result['status']} {result['seconds']}s "
            f"delivery={result['delivery_id']}"
        )
    tampered = api(client, "POST", "/api/send", json={"sample": "ci-failed", "tamper": True})
    state["sends"].append(tampered)
    print(f"署名を壊して送信: {tampered['status']} {tampered['response']}")
    for key in IN_WINDOW_RESEND:
        again = api(client, "POST", "/api/resend", json={"delivery_id": state["samples"][key]})
        again["event_key"] = event_key_for("github", again["delivery_id"])
        state["sends"].append(again)
        print(f"窓の内側で再送 {key}: {again['status']} delivery={again['delivery_id']}")
    save(args.state, state)
    bad = [
        x for x in state["sends"] if x["status"] != (401 if x.get("kind") == "tampered" else 202)
    ]
    if bad:
        sys.exit(f"期待と違う応答がある: {[(x['sample'], x['status']) for x in bad]}")


def timeline_by_key(client: httpx.Client) -> dict[str, dict]:
    return {row["event_key"]: row for row in api(client, "GET", "/api/timeline?limit=200")}


def expected_keys(state: dict) -> dict[str, str]:
    return {k: event_key_for("github", d) for k, d in state["samples"].items()}


def wait_until(client: httpx.Client, done, timeout_minutes: float, what: str) -> dict[str, dict]:
    deadline = time.monotonic() + timeout_minutes * 60
    while True:
        rows = timeline_by_key(client)
        if done(rows):
            return rows
        if time.monotonic() > deadline:
            sys.exit(f"{what} が {timeout_minutes} 分で揃わなかった")
        time.sleep(15)


def cmd_wait(client: httpx.Client, args) -> None:
    state = load(args.state)
    keys = expected_keys(state)

    def done(rows: dict[str, dict]) -> bool:
        if not all(k in rows and rows[k]["decisions"] for k in keys.values()):
            return False
        for sample in WAKE_RUN_SAMPLES:
            runs = rows[keys[sample]]["runs"]
            if not runs or runs[-1]["status"] not in ("completed", "failed"):
                return False
        return True

    rows = wait_until(client, done, args.timeout_minutes, "判断と run")
    state["waited_at"] = datetime.now(UTC).isoformat()
    save(args.state, state)
    print("判断と run が揃った")
    print(json.dumps(rows, ensure_ascii=False, indent=1)[:200000])


def cmd_late(client: httpx.Client, args) -> None:
    state = load(args.state)
    started = datetime.fromisoformat(state["started_at"])
    age = datetime.now(UTC) - started
    if age < timedelta(minutes=args.min_minutes):
        sys.exit(f"batch から {age} しかたっていない（{args.min_minutes} 分以上あける）")
    keys = expected_keys(state)
    state["late"] = {
        "at": datetime.now(UTC).isoformat(),
        "age_seconds": int(age.total_seconds()),
        "sends": [],
    }
    for sample in LATE_RESEND:
        t0 = time.monotonic()
        result = api(client, "POST", "/api/resend", json={"delivery_id": state["samples"][sample]})
        # 最初の1回は Ingest のコールドスタートを含みうる
        result["seconds"] = round(time.monotonic() - t0, 2)
        state["late"]["sends"].append(result)
        print(
            f"窓の外で再送 {sample}: {result['status']} {result['seconds']}s "
            f"delivery={result['delivery_id']}"
        )

    def done(rows: dict[str, dict]) -> bool:
        return all(
            any(
                d["decided_by"] == "dedupe"
                for d in rows.get(keys[s], {"decisions": []})["decisions"]
            )
            for s in LATE_RESEND
        )

    bad = [x for x in state["late"]["sends"] if x["status"] != 202]
    if bad:
        sys.exit(f"窓の外の再送が 202 でない: {[x['status'] for x in bad]}")
    rows = wait_until(client, done, args.timeout_minutes, "dedupe の判断")
    save(args.state, state)
    print("dedupe の判断が出た")
    for sample in LATE_RESEND:
        for d in rows[keys[sample]]["decisions"]:
            print(
                sample,
                d["id"],
                d["decision"],
                d["decided_by"],
                d["status"],
                f"seq={d['sequence_number']}",
            )


def cmd_report(client: httpx.Client, args) -> None:
    state = load(args.state)
    rows = timeline_by_key(client)
    for sample in SAMPLES:
        delivery = state["samples"].get(sample.key)
        if not delivery:
            continue
        row = rows.get(event_key_for("github", delivery))
        print(f"== {sample.key} delivery={delivery} 期待={sample.expected}")
        if row is None:
            print("   判断なし")
            continue
        for d in row["decisions"]:
            probs = d["probabilities"]
            print(
                f"   {d['id'][-34:]:34} {d['decision']:6} by={d['decided_by']:6} "
                f"rule={d['rule_id']} status={d['status']} seq={d['sequence_number']} "
                f"probs={probs} conf={d['confidence']}"
            )
        for run in row["runs"]:
            print(
                f"   run {run['id']} {run['status']} round_trips={run['round_trips']} "
                f"tools={run['tool_names']}"
            )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("command", choices=["batch", "wait", "late", "report"])
    parser.add_argument("--console", default="http://127.0.0.1:8765")
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--min-minutes", type=float, default=12)
    parser.add_argument("--timeout-minutes", type=float, default=10)
    args = parser.parse_args()
    with httpx.Client(base_url=args.console, timeout=180) as client:
        {"batch": cmd_batch, "wait": cmd_wait, "late": cmd_late, "report": cmd_report}[
            args.command
        ](client, args)


if __name__ == "__main__":
    main()
