"""Event Gateway の中核（設計書 4.1）。HTTP の枠組みに依存しない純粋関数だけを置く。

GitHub の webhook を、署名の検証、形式の検査、ソース登録簿との照合を通して CloudEvent にする。
署名は受け取った生のバイト列で計算する。JSON のパースは検証が通ってからにする。
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from fnmatch import fnmatchcase
from typing import Annotated, Any, Literal

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
)

GITHUB_SOURCE = "github"
WORKPLACE_SOURCE = "workplace"
CHAT_SOURCE = "chat"
CHAT_MESSAGE_TYPE = "com.contoso.chat.message.posted"
SIGNATURE_HEADER = "x-hub-signature-256"
EVENT_HEADER = "x-github-event"
DELIVERY_HEADER = "x-github-delivery"

# GitHub が受け付ける payload の上限は 25 MB だが、イベントは Service Bus のメッセージ本文に
# そのまま入る。Standard のメッセージは、プロパティを含めて 256 KB まで。包みの分を引いて決める。
# これを超えるものは claim check（Blob への退避）が要る。M2 では拒否する。
MAX_BODY_BYTES = 200_000
# CloudEvent にしたあとの JSON の上限（256 KB = 262,144 から余白を引いた）。
MAX_MESSAGE_BYTES = 250_000

_NAME_PATTERN = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_DELIVERY_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_WORKPLACE_TYPE_PATTERN = re.compile(r"^com\.contoso\.workplace\.[a-z][a-z0-9_]*\.[a-z][a-z0-9_]*$")
_WORKPLACE_ID_PATTERN = re.compile(r"^[a-z][a-z0-9-]{0,63}$")


class GatewayEvent(BaseModel):
    """Event Gateway が受け付けた CloudEvent（CloudEvents 1.0。設計書 6章）。"""

    model_config = ConfigDict(frozen=True, extra="forbid")

    specversion: Literal["1.0"] = "1.0"
    source: str  # ソース登録簿の ID
    id: str  # 送り元が振った ID。GitHub は X-GitHub-Delivery
    type: str  # com.github.<event>[.<action>]
    subject: str | None = None
    time: datetime
    data: dict[str, Any] | None = None  # 外から来た内容。信頼しない
    data_ref: str | None = None  # claim check は M2 では使わない

    @property
    def event_key(self) -> str:
        """source と id から決まる。Service Bus の MessageId と、判断ログのキーになる。"""
        return event_key_for(self.source, self.id)


def event_key_for(source: str, event_id: str) -> str:
    return hashlib.sha256(f"{source}\n{event_id}".encode()).hexdigest()[:32]


class _SourceBase(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    owner: str  # 担当部署
    trust: Literal["internal", "external"]
    types: list[str]  # 受け付ける type（fnmatch のパターン）


class HmacSource(_SourceBase):
    """GitHub。本文の署名（HMAC-SHA256）で送り元を確かめる。鍵は Key Vault の secret。"""

    auth: Literal["github-hmac-sha256"]
    secret_name: str  # 署名の鍵を持つ Key Vault の secret 名


class PrincipalSource(_SourceBase):
    """模擬の職場。組み込みの認証が付ける `X-MS-CLIENT-PRINCIPAL-ID` を、設定の ID と比べる。"""

    auth: Literal["easy-auth-principal"]


class InternalSource(_SourceBase):
    """チャットアプリ。ingest を通らず、アプリが events キューに直接送る。"""

    auth: Literal["internal"]


SourceDef = Annotated[HmacSource | PrincipalSource | InternalSource, Field(discriminator="auth")]


class SourceRegistry(BaseModel):
    """送り元ごとの受け付け条件。新しい送り元は1項目足せば受けられる（設計書 4.1）。"""

    model_config = ConfigDict(frozen=True, extra="forbid")

    sources: dict[str, SourceDef]

    def accepts(self, source: str, event_type: str) -> bool:
        definition = self.sources.get(source)
        return definition is not None and any(
            fnmatchcase(event_type, pattern) for pattern in definition.types
        )

    def hmac_secret_name(self, source: str) -> str:
        """署名の鍵を持つ Key Vault の secret 名。署名で確かめる送り元だけが持つ。"""
        definition = self.sources[source]
        if not isinstance(definition, HmacSource):
            raise ValueError(f"{source} は署名（HMAC）で確かめる送り元ではない")
        return definition.secret_name


@dataclass(frozen=True)
class Accepted:
    event: GatewayEvent


@dataclass(frozen=True)
class Ignored:
    """検証は通ったが、キューに入れないもの（ping）。送り元には 2xx を返す。"""

    reason: str


@dataclass(frozen=True)
class Rejected:
    status: int  # 400 形式、401 署名、413 大きすぎ、422 未登録の type
    reason: str


def verify_signature(secret: bytes, raw_body: bytes, header: str | None) -> bool:
    """`sha256=<hex>` を、生の本文から計算した値と定数時間で比べる。"""
    if not header or not header.startswith("sha256="):
        return False
    return hmac.compare_digest(sign(secret, raw_body).encode(), header.encode())


def sign(secret: bytes, raw_body: bytes) -> str:
    """送る側（運用コンソール）が使う。verify_signature と同じ式。"""
    return "sha256=" + hmac.new(secret, raw_body, hashlib.sha256).hexdigest()


def ingest_github(
    headers: Mapping[str, str],
    raw_body: bytes,
    secret: bytes,
    registry: SourceRegistry,
    now: datetime,
) -> Accepted | Ignored | Rejected:
    if not secret:
        # 鍵がないまま受け付けると、誰でも署名できる。呼び出し側が先に止める。
        raise ValueError("署名の鍵が空")
    lowered = {k.lower(): v for k, v in headers.items()}

    if len(raw_body) > MAX_BODY_BYTES:
        return Rejected(413, f"本文が {MAX_BODY_BYTES} バイトを超えている")
    if not verify_signature(secret, raw_body, lowered.get(SIGNATURE_HEADER)):
        return Rejected(401, "署名が合わない")

    event_name = lowered.get(EVENT_HEADER, "")
    delivery_id = lowered.get(DELIVERY_HEADER, "")
    if not _NAME_PATTERN.fullmatch(event_name):
        return Rejected(400, f"{EVENT_HEADER} が読めない")
    if not _DELIVERY_PATTERN.fullmatch(delivery_id):
        return Rejected(400, f"{DELIVERY_HEADER} が読めない")

    try:
        payload = json.loads(raw_body)
    except ValueError:
        return Rejected(400, "本文が JSON ではない")
    if not isinstance(payload, dict):
        return Rejected(400, "本文が JSON のオブジェクトではない")

    if event_name == "ping":
        return Ignored("ping")

    action = payload.get("action")
    if action is not None and not (isinstance(action, str) and _NAME_PATTERN.fullmatch(action)):
        return Rejected(400, "action が読めない")
    event_type = f"com.github.{event_name}" + (f".{action}" if action else "")
    if not registry.accepts(GITHUB_SOURCE, event_type):
        return Rejected(422, f"{event_type} は登録簿にない")

    repo = github_repo(payload)
    if repo is None:
        return Rejected(400, "repository.full_name がない")
    event = GatewayEvent(
        source=GITHUB_SOURCE,
        id=delivery_id,
        type=event_type,
        subject=_subject(event_name, repo, payload),
        time=now,
        data=payload,
    )
    if len(event.model_dump_json(exclude_none=True).encode()) > MAX_MESSAGE_BYTES:
        return Rejected(413, f"CloudEvent が {MAX_MESSAGE_BYTES} バイトを超える")
    return Accepted(event)


class WorkplaceData(BaseModel):
    """業務システムの変化の中身。記録の全文を持つ。隠しラベルなど、ほかの項目は受けない（21.16）。"""

    model_config = ConfigDict(frozen=True, extra="forbid")

    workplace: str  # 職場の ID。振り分けの鍵（例 k2-door）
    record: dict[str, Any]  # 記録の全文。id は職場の中で一意

    @field_validator("workplace")
    @classmethod
    def _workplace_is_simple(cls, value: str) -> str:
        if not _WORKPLACE_ID_PATTERN.fullmatch(value):
            raise ValueError("workplace は小文字の英数字とハイフン")
        return value

    @field_validator("record")
    @classmethod
    def _record_has_an_id(cls, value: dict[str, Any]) -> dict[str, Any]:
        record_id = value.get("id")
        if not (isinstance(record_id, str) and _DELIVERY_PATTERN.fullmatch(record_id)):
            raise ValueError("record.id は英数字と . _ - の文字列")
        return value


class WorkplaceEnvelope(BaseModel):
    """`POST /workplace` の本文。CloudEvents 1.0 に近い形で、subject は ingest が決める。"""

    model_config = ConfigDict(frozen=True, extra="forbid")

    specversion: Literal["1.0"] = "1.0"
    source: Literal["workplace"] = "workplace"
    id: str
    type: str  # com.contoso.workplace.<種類>.<動作>
    time: AwareDatetime
    data: WorkplaceData

    @field_validator("id")
    @classmethod
    def _id_is_simple(cls, value: str) -> str:
        if not _DELIVERY_PATTERN.fullmatch(value):
            raise ValueError("id は英数字と . _ - の文字列")
        return value


def ingest_workplace(raw_body: bytes, registry: SourceRegistry) -> Accepted | Rejected:
    """模擬の職場の記録の変化を CloudEvent にする。呼び出した主体の確認は呼び出し側が先に行う。"""
    if len(raw_body) > MAX_BODY_BYTES:
        return Rejected(413, f"本文が {MAX_BODY_BYTES} バイトを超えている")
    try:
        envelope = WorkplaceEnvelope.model_validate_json(raw_body)
    except ValidationError as e:
        return Rejected(400, f"CloudEvent として読めない（{e.error_count()} 件の誤り）")
    if not _WORKPLACE_TYPE_PATTERN.fullmatch(envelope.type):
        return Rejected(400, "type は com.contoso.workplace.<種類>.<動作> の形にする")
    if not registry.accepts(WORKPLACE_SOURCE, envelope.type):
        return Rejected(422, f"{envelope.type} は登録簿にない")
    event = GatewayEvent(
        source=WORKPLACE_SOURCE,
        id=envelope.id,
        type=envelope.type,
        subject=f"{envelope.data.workplace}/{envelope.data.record['id']}",
        time=envelope.time,
        data=envelope.data.model_dump(mode="json"),
    )
    if len(event.model_dump_json(exclude_none=True).encode()) > MAX_MESSAGE_BYTES:
        return Rejected(413, f"CloudEvent が {MAX_MESSAGE_BYTES} バイトを超える")
    return Accepted(event)


def github_repo(payload: Mapping[str, Any]) -> str | None:
    repository = payload.get("repository")
    name = repository.get("full_name") if isinstance(repository, dict) else None
    return name if isinstance(name, str) and name else None


def _subject(event_name: str, repo: str, payload: Mapping[str, Any]) -> str:
    for key in ("issue", "pull_request", "alert"):
        obj = payload.get(key)
        number = obj.get("number") if isinstance(obj, dict) else None
        if isinstance(number, int) and not isinstance(number, bool):
            return f"{repo}#{number}"
    ref = payload.get("ref") if event_name == "push" else None
    run = payload.get("workflow_run")
    ref = ref or (run.get("head_branch") if isinstance(run, dict) else None)
    return f"{repo}@{ref}" if isinstance(ref, str) and ref else repo


def resolve_path(data: Any, path: str) -> list[Any]:
    """ドット区切りのパスで値を集める。配列は各要素に降りる。なければ空のリスト。

    `issue.labels.name` は、issue.labels の各要素の name を返す。
    """
    nodes = [data]
    for segment in path.split("."):
        next_nodes: list[Any] = []
        for node in nodes:
            for item in node if isinstance(node, list) else [node]:
                if isinstance(item, dict) and segment in item:
                    next_nodes.append(item[segment])
        nodes = next_nodes
    flat: list[Any] = []
    for node in nodes:
        flat.extend(node if isinstance(node, list) else [node])
    return flat


# 要約に入れる項目（ラベル、パス）。モデルとエージェントに渡す、外から来た内容の抜粋。
_SUMMARY_FIELDS = (
    (
        "title",
        (
            "issue.title",
            "pull_request.title",
            "workflow_run.name",
            "alert.security_advisory.summary",
            "record.title",
        ),
    ),
    ("action", ("action",)),
    ("labels", ("issue.labels.name", "pull_request.labels.name")),
    ("assignees", ("issue.assignees.login",)),
    ("conclusion", ("workflow_run.conclusion",)),
    ("branch", ("workflow_run.head_branch",)),
    # 読み取りのツールに渡す ID。要約にないと、エージェントは run の ID を知らずに推測する。
    ("run_id", ("workflow_run.id",)),
    ("head_sha", ("workflow_run.head_sha",)),
    ("severity", ("alert.security_advisory.severity",)),
    # Dependabot の警告。どの依存が、どの範囲で影響を受け、直った版があるか（設計書 20.14）。
    # パスは REST の Dependabot alert のスキーマによる。webhook の説明は `alert` としか書いていない
    ("advisory", ("alert.security_advisory.ghsa_id", "alert.security_advisory.cve_id")),
    ("package", ("alert.dependency.package.name",)),
    ("ecosystem", ("alert.dependency.package.ecosystem",)),
    ("manifest", ("alert.dependency.manifest_path",)),
    ("vulnerable_range", ("alert.security_vulnerability.vulnerable_version_range",)),
    ("first_patched", ("alert.security_vulnerability.first_patched_version.identifier",)),
    ("sender", ("sender.login",)),
    # 模擬の職場（workplace）の記録と、チャット（chat）の書き込み
    ("workplace", ("workplace",)),
    ("record_id", ("record.id",)),
    ("project", ("project_id",)),
    ("author", ("author.name",)),
)
# 本文は、イベントそのものの文を先に探す。コメントやレビューのイベントには、それが付いた
# Issue や PR の本文も入っている。Issue を先に探すと、コメントに何が書かれたかが要約に
# 入らない（M7 の単位 C で、「止まっています」というコメントを、Triage のモデルも
# エージェントも見ずに判断していた。設計書 20.32）
_BODY_PATHS = (
    "comment.body",
    "review.body",
    "issue.body",
    "pull_request.body",
    "record.body",
    "text",
)


def _has_null_patched_version(data: Mapping[str, Any]) -> bool:
    """Dependabot の警告で `first_patched_version` が null（直った版がない）か。"""
    alert = data.get("alert")
    vulnerability = alert.get("security_vulnerability") if isinstance(alert, dict) else None
    return (
        isinstance(vulnerability, dict)
        and "first_patched_version" in vulnerability
        and vulnerability["first_patched_version"] is None
    )


def summarize(event: GatewayEvent, body_limit: int = 1000) -> str:
    """イベントの要約。type、subject、タイトル、ラベル、送信者と、本文の先頭 body_limit 文字。"""
    data = event.data or {}
    lines = [f"type: {event.type}", f"subject: {event.subject or '-'}"]
    for label, paths in _SUMMARY_FIELDS:
        values = [str(v) for path in paths for v in resolve_path(data, path) if v is not None]
        if values:
            lines.append(f"{label}: {', '.join(dict.fromkeys(values))}")
    if _has_null_patched_version(data):
        # 項目がないのと「直った版がまだない」は違う。後者は null で来るので、明示する
        lines.append("first_patched: none (no fixed version has been released yet)")
    for path in _BODY_PATHS:
        body = next((v for v in resolve_path(data, path) if isinstance(v, str) and v), None)
        if body:
            lines.append(f"body: {body[:body_limit]}")
            break
    return "\n".join(lines)
