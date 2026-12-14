"""単位 C の評価の、外に触れない部分（設計書 20.26）。

台本（demo/eval/script.yaml）、実行の記録の型、イベントを項目に結びつける照合、静止の判定、
指標の計算、報告の書き出し。Azure にも GitHub にも触れない。実行は scripts/eval_run.py。
"""

from __future__ import annotations

import re
import statistics
from collections.abc import Iterable, Sequence
from datetime import datetime, timedelta
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field

SCRIPT_PATH = Path(__file__).resolve().parent.parent / "demo" / "eval" / "script.yaml"
ITEM_COUNT = 26
CI_ITEMS = (17, 18)  # 18 は 17 の失敗の再実行。17 の run が終わった直後に起こす
LABEL_PATTERN = re.compile(r"^[a-z][a-z0-9]{0,11}$")
GAP_MINUTES = 10  # 設計書 12.3 の「同じワークフローの失敗が 10 分以内に続いたら」

Label = Literal["wake", "record", "ignore", "none"]
Decision = Literal["wake", "record", "ignore"]


# ---- 台本 ----


class ScriptItem(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    id: int
    how: Literal["real", "synthetic", "chat"]
    action: str
    event: str
    triage: Label
    triage_star: bool = False
    should_post: bool
    facts: str


def load_script(path: Path = SCRIPT_PATH) -> list[ScriptItem]:
    items = [ScriptItem.model_validate(i) for i in yaml.safe_load(path.read_text("utf-8"))["items"]]
    if [i.id for i in items] != list(range(1, ITEM_COUNT + 1)):
        raise ValueError(f"台本の id は 1 から {ITEM_COUNT} まで順に並べる")
    return items


Step = tuple[Literal["item", "interlude"], str]


def execution_plan(selected: Iterable[int] | None = None) -> list[Step]:
    """実行する順。項目は id の昇順で、1 件ずつ。

    interlude（revert-main）は、17 か 18 のうち最後に実行する項目の直後に入れる。main の CI が
    壊れたままだと、後の PR のマージ（20、21）が main の CI の失敗を起こし、その wake が混ざる。
    """
    ids = sorted(set(range(1, ITEM_COUNT + 1) if selected is None else selected))
    if any(i < 1 or i > ITEM_COUNT for i in ids):
        raise ValueError(f"項目は 1 から {ITEM_COUNT}")
    ci = [i for i in ids if i in CI_ITEMS]
    plan: list[Step] = []
    for i in ids:
        plan.append(("item", str(i)))
        if ci and i == ci[-1]:
            plan.append(("interlude", "revert-main"))
    return plan


# ---- 記録の型 ----


class Artifact(BaseModel):
    """項目が作ったもの。cleanup が戻す。"""

    kind: Literal["issue", "pr", "branch", "comment", "main_change", "followup", "manifest"]
    ref: str  # issue と pr は番号、branch は名前、comment は id、followup は timer_id
    note: str = ""


class EventObs(BaseModel):
    event_key: str
    event_type: str
    subject: str | None = None
    decision: Decision
    decided_by: Literal["rule", "model"]
    rule_id: str | None = None
    confidence: float | None = None
    received_at: datetime
    decided_at: datetime
    primary: bool = False


class RunObs(BaseModel):
    run_id: str
    status: str
    started_at: datetime | None = None
    finished_at: datetime | None = None
    round_trips: int | None = None
    tool_names: list[str] = []
    # この run の束にあった、項目の wake でないイベント（別の項目やタイマー）。混ざった印
    foreign_event_ids: list[str] = []

    @property
    def seconds(self) -> float | None:
        if self.started_at and self.finished_at:
            return (self.finished_at - self.started_at).total_seconds()
        return None


class PostObs(BaseModel):
    message_id: str
    run_id: str
    thread_key: str
    text: str
    approval_card: bool = False
    created_at: datetime
    delivery_status: str = ""


class ItemState(BaseModel):
    id: int
    status: Literal["pending", "started", "done"] = "pending"
    started_at: datetime | None = None
    settled_at: datetime | None = None
    in_contact_hours: bool = True
    # 合成のイベントを送ったときの Ingest の HTTP の状態。202 以外は項目が成り立たない
    deliveries: list[int] = []
    events: list[EventObs] = []
    runs: list[RunObs] = []
    posts: list[PostObs] = []
    followups_created: list[str] = []
    suspensions_created: list[str] = []
    artifacts: list[Artifact] = []
    # 理由があるとき、その指標からこの項目を外す
    triage_invalid: str | None = None
    agent_invalid: str | None = None
    notes: list[str] = []

    @property
    def woke(self) -> bool:
        """項目のイベントのどれかが wake なら起こした（設計書 20.27 の定義）。"""
        return any(e.decision == "wake" for e in self.events)

    @property
    def posted(self) -> bool:
        return bool(self.posts)


class RunState(BaseModel):
    label: str
    started_at: datetime
    items: list[ItemState]
    # 項目のあいだで引き継ぐ値（Issue や PR の番号、17 の run の ID など）
    context: dict[str, int | str] = {}
    # 項目の外で行った操作（revert-main）と、そのイベント。指標には入れない
    interludes: dict[str, list[EventObs]] = {}
    notes: list[str] = []
    # cleanup が起こしたイベントと、その記録。指標には入れない
    cleanup_events: list[EventObs] = []
    cleanup_posts: list[PostObs] = []
    cleanup_log: list[str] = []
    cleanup_done: bool = False

    def item(self, item_id: int) -> ItemState:
        return self.items[item_id - 1]


def new_state(label: str, now: datetime) -> RunState:
    return RunState(
        label=label,
        started_at=now,
        items=[ItemState(id=i) for i in range(1, ITEM_COUNT + 1)],
    )


# ---- イベントを項目に結びつける ----


class EventFacts(BaseModel):
    """照合に使う、イベントの項目。判断ログと、控えの本文から取り出したもの（本文そのものは持たない）。"""

    event_key: str
    event_type: str
    subject: str | None = None
    received_at: datetime
    run_id: int | None = None
    run_attempt: int | None = None
    run_name: str | None = None
    conclusion: str | None = None
    branch: str | None = None
    head_sha: str | None = None
    package: str | None = None


def _dict(value: object) -> dict:
    return value if isinstance(value, dict) else {}


def facts_from_event(
    event_key: str,
    event_type: str,
    subject: str | None,
    received_at: datetime,
    data: dict | None,
) -> EventFacts:
    """判断ログの項目と、控えの本文（webhook の payload）から、照合に使う項目だけを取り出す。"""
    data = data or {}
    run = _dict(data.get("workflow_run"))
    pull = _dict(data.get("pull_request"))
    head = _dict(pull.get("head"))
    package = _dict(_dict(_dict(data.get("alert")).get("dependency")).get("package"))
    return EventFacts(
        event_key=event_key,
        event_type=event_type,
        subject=subject,
        received_at=received_at,
        run_id=run.get("id"),
        run_attempt=run.get("run_attempt"),
        run_name=run.get("name"),
        conclusion=run.get("conclusion"),
        branch=run.get("head_branch") or head.get("ref"),
        head_sha=run.get("head_sha") or data.get("after") or head.get("sha"),
        package=package.get("name"),
    )


class Match(BaseModel):
    """書いた項目がすべて合うイベントに当たる。時刻の after は、受け取った時刻がそれ以降のもの。"""

    model_config = ConfigDict(frozen=True, extra="forbid")

    type: str | None = None  # fnmatch。com.github.issues.opened など
    subject: str | None = None
    event_key: str | None = None
    run_id: int | None = None
    run_name_prefix: str | None = None
    conclusion: str | None = None
    branch: str | None = None
    head_sha: str | None = None
    package: str | None = None
    after: datetime | None = None

    def matches(self, f: EventFacts) -> bool:
        checks = (
            self.type is None or fnmatchcase(f.event_type, self.type),
            self.subject is None or f.subject == self.subject,
            self.event_key is None or f.event_key == self.event_key,
            self.run_id is None or f.run_id == self.run_id,
            self.run_name_prefix is None or (f.run_name or "").startswith(self.run_name_prefix),
            self.conclusion is None or f.conclusion == self.conclusion,
            self.branch is None or f.branch == self.branch,
            self.head_sha is None or f.head_sha == self.head_sha,
            self.package is None or f.package == self.package,
            self.after is None or f.received_at >= self.after,
        )
        return all(checks)


class Attribution(BaseModel):
    """項目のイベントを見分ける条件。identity のどれかに当たれば項目のもの、primary は項目の主役。

    識別は、Issue と PR の番号、ブランチ、sha、run の ID、パッケージ名、配信の ID で行う。
    時刻の窓では行わない（同じリポジトリで別の作業が動いていても、混ざらないように）。"""

    identity: list[Match]
    primary: list[Match]

    def split(self, facts: Sequence[EventFacts]) -> tuple[list[EventFacts], set[str]]:
        """項目のイベントと、そのうち主役の event_key。"""
        mine = [f for f in facts if any(m.matches(f) for m in self.identity)]
        primary = {f.event_key for f in mine if any(m.matches(f) for m in self.primary)}
        return mine, primary


def within_gap(first: datetime, second: datetime, minutes: int = GAP_MINUTES) -> bool:
    """17 の失敗から 18 の失敗までが、まとめる窓（10 分）の中か。"""
    return timedelta(0) <= second - first <= timedelta(minutes=minutes)


def apply_validity(
    item: ItemState,
    script: ScriptItem,
    *,
    primary_seen: bool,
    pending_wakes: int,
    in_contact_hours: bool,
) -> None:
    """項目を指標から外す理由を付ける。外れたものは「起こさなかった」「投稿しなかった」と数えない。

    主役のイベントが届かない、wake の run が終わらない、連絡してよい時間の外で動かした、
    run に別のイベントが混ざった。どれも、システムの判断ではなく測り方の失敗だから。
    """
    if script.how != "chat" and not primary_seen:
        item.triage_invalid = "主役のイベントが届かなかった（時間切れ）"
    if script.how == "synthetic" and any(code != 202 for code in item.deliveries):
        item.triage_invalid = f"Ingest が 202 を返さなかった（{item.deliveries}）"
    if pending_wakes:
        item.agent_invalid = f"wake の run が終わらなかった（受領証がない {pending_wakes} 件）"
    elif not in_contact_hours:
        item.agent_invalid = "連絡してよい時間の外で実行した"
    elif any(r.foreign_event_ids for r in item.runs):
        item.agent_invalid = "run の束に、この項目のものでないイベントが混ざった"
    elif item.triage_invalid:
        item.agent_invalid = f"Triage の側が成り立たない（{item.triage_invalid}）"


def set_manifest_line(text: str, package: str, version: str, header: str) -> str:
    """requirements.txt の text で、package を version に固定する。あれば置き換え、なければ足す。"""
    lines = text.splitlines() if text else header.splitlines()
    wanted = f"{package}=={version}"
    pattern = re.compile(rf"^{re.escape(package)}\s*==", re.IGNORECASE)
    replaced = [wanted if pattern.match(line) else line for line in lines]
    if wanted not in replaced:
        replaced.append(wanted)
    return "\n".join(replaced) + "\n"


# ---- 静止の判定 ----


class Snapshot(BaseModel):
    events: int  # 項目に結びついたイベントの数
    primary_seen: bool
    pending_wakes: int  # wake にしたのに、まだ受領証がないイベントの数
    actions_active: bool  # リポジトリの Actions に、待ちか実行中の run がある


class Verdict(BaseModel):
    kind: Literal["wait", "settled", "timeout"]
    reason: str = ""


class Settler:
    """項目が終わった（静止した）かを決める。時計は外から渡す。

    主役のイベントが見えて、wake の run がすべて受領証に至り、Actions が空で、かつ何も新しく
    起きないまま quiet 秒が過ぎたら、静止。次の項目の起こしは、この判定のあとにする。
    """

    def __init__(self, started: float, *, quiet: float, timeout: float) -> None:
        self._started = started
        self._quiet = quiet
        self._timeout = timeout
        self._last_activity = started
        self._last: Snapshot | None = None

    def observe(self, now: float, snap: Snapshot) -> Verdict:
        last = self._last
        if (
            snap.actions_active
            or last is None
            or snap.events != last.events
            or snap.pending_wakes != last.pending_wakes
            or snap.primary_seen != last.primary_seen
        ):
            self._last_activity = now
        self._last = snap
        if (
            snap.primary_seen
            and snap.pending_wakes == 0
            and not snap.actions_active
            and now - self._last_activity >= self._quiet
        ):
            return Verdict(kind="settled")
        if now - self._started >= self._timeout:
            return Verdict(kind="timeout", reason=self._why_not(snap))
        return Verdict(kind="wait", reason=self._why_not(snap))

    @staticmethod
    def _why_not(snap: Snapshot) -> str:
        if not snap.primary_seen:
            return "主役のイベントがまだ見えない"
        if snap.pending_wakes:
            return f"wake の run の受領証を待っている（{snap.pending_wakes} 件）"
        if snap.actions_active:
            return "Actions の run が動いている"
        return "新しい動きがないまま quiet の秒数を待っている"


# ---- 伏せる ----

_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_GUID = re.compile(r"\b[0-9a-fA-F]{8}-(?:[0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}\b")


class Redactor:
    """記録に入れる文字から、開発者の表示名、メールアドレス、oid（GUID）を伏せる。"""

    def __init__(self, names: Iterable[str] = ()) -> None:
        self._names = sorted({n for n in names if n and len(n) >= 2}, key=len, reverse=True)

    def __call__(self, text: str) -> str:
        for name in self._names:
            text = text.replace(name, "<表示名>")
        return _GUID.sub("<id>", _EMAIL.sub("<メール>", text))


# ---- 指標 ----


class Confusion(BaseModel):
    tp: int = 0
    fp: int = 0
    fn: int = 0
    tn: int = 0

    def add(self, predicted: bool, actual: bool) -> None:
        if predicted and actual:
            self.tp += 1
        elif predicted:
            self.fp += 1
        elif actual:
            self.fn += 1
        else:
            self.tn += 1

    @property
    def n(self) -> int:
        return self.tp + self.fp + self.fn + self.tn

    @property
    def precision(self) -> float | None:
        return self.tp / (self.tp + self.fp) if self.tp + self.fp else None

    @property
    def recall(self) -> float | None:
        return self.tp / (self.tp + self.fn) if self.tp + self.fn else None


class Metrics(BaseModel):
    triage: Confusion = Field(default_factory=Confusion)
    # 18 の正解を、10 分のまとめを入れた後の record にした場合（labels.md の注）
    triage_star_as_record: Confusion = Field(default_factory=Confusion)
    agent_e2e: Confusion = Field(default_factory=Confusion)
    agent_only: Confusion = Field(default_factory=Confusion)
    agent_only_with_chat: Confusion = Field(default_factory=Confusion)
    model_decisions: int = 0
    decisions: int = 0
    round_trips: list[int] = []
    run_seconds: list[float] = []
    invalid: list[str] = []  # 「項目 N（理由）」

    def merge(self, other: Metrics) -> Metrics:
        merged = Metrics()
        for field in (
            "triage",
            "triage_star_as_record",
            "agent_e2e",
            "agent_only",
            "agent_only_with_chat",
        ):
            total = Confusion()
            for part in (getattr(self, field), getattr(other, field)):
                total.tp += part.tp
                total.fp += part.fp
                total.fn += part.fn
                total.tn += part.tn
            setattr(merged, field, total)
        merged.model_decisions = self.model_decisions + other.model_decisions
        merged.decisions = self.decisions + other.decisions
        merged.round_trips = self.round_trips + other.round_trips
        merged.run_seconds = self.run_seconds + other.run_seconds
        merged.invalid = self.invalid + other.invalid
        return merged

    @property
    def model_share(self) -> float | None:
        return self.model_decisions / self.decisions if self.decisions else None


def score(script: Sequence[ScriptItem], state: RunState) -> Metrics:
    """1 回の実行の指標。

    - Triage: wake を正例。項目に結びついたイベントのどれかが wake なら「起こした」。正解が none
      （チャット）の項目は入れない。
    - エージェント: 「投稿した」を正例。通しは、有効なすべての項目。単体は、Triage が wake にした
      項目（チャットの項目は Triage を通らないので入れない）。チャットを足した行も別に出す。
    - triage_invalid の項目は Triage から、agent_invalid の項目はエージェントの指標から外す
      （主役のイベントが届かなかった、run が終わらなかった、連絡してよい時間の外、など）。
    """
    m = Metrics()
    by_id = {i.id: i for i in script}
    for item in state.items:
        if item.status == "pending":
            continue  # 実行していない項目（--items で絞った実行）は、指標にも列挙にも入れない
        s = by_id[item.id]
        label = f"項目 {item.id}"
        if item.triage_invalid and s.triage != "none":
            m.invalid.append(f"{label}（Triage: {item.triage_invalid}）")
        if item.agent_invalid:
            m.invalid.append(f"{label}（エージェント: {item.agent_invalid}）")
        triage_ok = s.triage != "none" and item.triage_invalid is None
        if triage_ok:
            m.triage.add(item.woke, s.triage == "wake")
            m.triage_star_as_record.add(item.woke, s.triage == "wake" and not s.triage_star)
            m.decisions += len(item.events)
            m.model_decisions += sum(e.decided_by == "model" for e in item.events)
        if item.agent_invalid is None and item.triage_invalid is None:
            m.agent_e2e.add(item.posted, s.should_post)
            if s.triage == "none":
                m.agent_only_with_chat.add(item.posted, s.should_post)
            elif item.woke:
                m.agent_only.add(item.posted, s.should_post)
                m.agent_only_with_chat.add(item.posted, s.should_post)
    seen: set[str] = set()
    for item in state.items:
        for run in item.runs:
            if run.run_id in seen:
                continue
            seen.add(run.run_id)
            if run.round_trips is not None:
                m.round_trips.append(run.round_trips)
            if run.seconds is not None:
                m.run_seconds.append(run.seconds)
    return m


# ---- 報告 ----


def _ratio(c: Confusion, which: Literal["precision", "recall"]) -> str:
    value = c.precision if which == "precision" else c.recall
    den = c.tp + (c.fp if which == "precision" else c.fn)
    return f"{value:.2f} ({c.tp}/{den})" if value is not None else f"n/a ({c.tp}/{den})"


def _spread(values: Sequence[float], digits: int = 1) -> str:
    if not values:
        return "n/a"
    return (
        f"平均 {statistics.fmean(values):.{digits}f}、"
        f"中央値 {statistics.median(values):.{digits}f}、"
        f"最大 {max(values):.{digits}f}（{len(values)} run）"
    )


def metrics_table(labels: Sequence[str], per_run: Sequence[Metrics]) -> str:
    total = Metrics()
    for m in per_run:
        total = total.merge(m)
    columns = [*labels, "合計"]
    cols = [*per_run, total]

    def row(name: str, cell) -> str:
        return f"| {name} | " + " | ".join(cell(m) for m in cols) + " |"

    lines = [
        "| 指標 | " + " | ".join(columns) + " |",
        "|---|" + "---|" * len(columns),
        row("Triage の適合率（wake を正例）", lambda m: _ratio(m.triage, "precision")),
        row("Triage の再現率", lambda m: _ratio(m.triage, "recall")),
        row(
            "Triage の適合率（18 の正解を record にした場合）",
            lambda m: _ratio(m.triage_star_as_record, "precision"),
        ),
        row(
            "Triage の再現率（18 の正解を record にした場合）",
            lambda m: _ratio(m.triage_star_as_record, "recall"),
        ),
        row("エージェントの適合率（通し、投稿を正例）", lambda m: _ratio(m.agent_e2e, "precision")),
        row("エージェントの再現率（通し）", lambda m: _ratio(m.agent_e2e, "recall")),
        row(
            "エージェント単体の適合率（Triage が wake にした項目）",
            lambda m: _ratio(m.agent_only, "precision"),
        ),
        row("エージェント単体の再現率", lambda m: _ratio(m.agent_only, "recall")),
        row(
            "エージェント単体の適合率（チャットの項目を含む）",
            lambda m: _ratio(m.agent_only_with_chat, "precision"),
        ),
        row(
            "エージェント単体の再現率（チャットの項目を含む）",
            lambda m: _ratio(m.agent_only_with_chat, "recall"),
        ),
        row(
            "モデルに回した判断の割合",
            lambda m: (
                f"{m.model_share:.2f} ({m.model_decisions}/{m.decisions})"
                if m.model_share is not None
                else f"n/a ({m.model_decisions}/{m.decisions})"
            ),
        ),
        row("往復の回数", lambda m: _spread([float(x) for x in m.round_trips])),
        row("run の所要（秒）", lambda m: _spread(m.run_seconds)),
        row("有効な項目（Triage / エージェント通し）", lambda m: f"{m.triage.n} / {m.agent_e2e.n}"),
    ]
    return "\n".join(lines)


def _cell(text: str) -> str:
    return text.replace("|", "\\|").replace("\r", "").replace("\n", "<br>")


def _decisions_cell(item: ItemState) -> str:
    if not item.events:
        return "（イベントなし）"
    parts = []
    for e in sorted(item.events, key=lambda e: e.decided_at):
        by = f"{e.decided_by}:{e.rule_id}" if e.rule_id else e.decided_by
        star = "*" if e.primary else ""
        parts.append(f"{e.event_type}{star} → {e.decision}（{by}）")
    return "<br>".join(_cell(p) for p in parts)


def item_listing(
    script: Sequence[ScriptItem], labels: Sequence[str], states: Sequence[RunState]
) -> str:
    """項目ごとに、回ごとの結果と投稿の本文。採点の列は空にしてある（人が事実の列と照らして付ける）。"""
    out: list[str] = []
    for s in script:
        post = "する" if s.should_post else "しない"
        out.append(f"### 項目 {s.id}: {s.event}")
        out.append("")
        out.append(f"- 正解: Triage {s.triage}{'*' if s.triage_star else ''}、投稿 {post}")
        out.append(f"- 投稿に入るべき事実 / 備考: {s.facts or '（なし）'}")
        out.append("")
        out.append("| 回 | 有効 | Triage の判断（* は主役） | 起こした | 投稿の本文 | 採点 |")
        out.append("|---|---|---|---|---|---|")
        for label, state in zip(labels, states, strict=True):
            item = state.item(s.id)
            if item.status == "pending":
                out.append(f"| {label} | 未実行 | — | — | — | |")
                continue
            invalid = "; ".join(x for x in (item.triage_invalid, item.agent_invalid) if x)
            woke = "—" if s.triage == "none" else ("はい" if item.woke else "いいえ")
            if item.posts:
                texts = "<br>".join(
                    _cell(f"[{p.thread_key}{'・承認カード' if p.approval_card else ''}] {p.text}")
                    for p in item.posts
                )
            else:
                texts = "（投稿なし）"
            out.append(
                f"| {label} | {_cell(invalid) if invalid else 'ok'} | {_decisions_cell(item)} "
                f"| {woke} | {texts} | |"
            )
        out.append("")
    return "\n".join(out)


def render_report(
    script: Sequence[ScriptItem], labels: Sequence[str], states: Sequence[RunState]
) -> str:
    per_run = [score(script, s) for s in states]
    sections = ["## 指標", "", metrics_table(labels, per_run), ""]
    invalid = [f"- {lbl}: {x}" for lbl, m in zip(labels, per_run, strict=True) for x in m.invalid]
    if invalid:
        sections += ["## 指標から外した項目", "", *invalid, ""]
    notes = [f"- {s.label}: {n}" for s in states for n in s.notes]
    if notes:
        sections += ["## 実行の注記", "", *notes, ""]
    sections += ["## 項目ごとの結果（採点用）", "", item_listing(script, labels, states)]
    return "\n".join(sections)
