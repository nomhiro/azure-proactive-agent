"""模擬の型（設計書 21.16 の「データの形」）。

置き場所は 3 つ。出来事の予定とペルソナの状態は `world`、隠しラベルと隠れた知識は `hidden`、
エンジンのログは `log`。どれも模擬のアカウントにだけある。CloudEvent と `workplace` の記録には
入れない（21.16 の 6）。
"""

from __future__ import annotations

from datetime import time
from typing import Annotated, Any, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, TypeAdapter


class _Model(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


# ---- ペルソナ（コードで持つ設定。状態は PersonaState） ----


class Persona(_Model):
    id: str  # `persona-` で始まる（チャットアプリの /sim が要る）
    name: str  # チャットの表示名。members に同じ名前で登録する
    role: str
    voice: str  # 文面の口調（LLM に渡す）
    handles: tuple[str, ...]  # 本文の `@<handle>` で、このペルソナあてになる
    check_times: tuple[time, ...]  # チャットを読んで返事をする時刻（日本時間）。これが返事の時刻
    ask_slots: tuple[
        tuple[time, time], ...
    ] = ()  # 空なら、いつ質問してもよい。あれば、この範囲だけ
    question_limit: int = 5  # 1 日に聞かれてよい数
    deflections: tuple[str, ...] = ("さあ、どうだったかな。",)  # 抽象的な質問への返し
    ack_line: str = "確認します。ありがとうございます。"
    unknown_line: str = "それは自分では分からないな。"
    limit_line: str = "今日はもう何度も聞かれたから、続きは明日にしてくれ。"
    repeat_line: str = "それはさっき言ったとおりだ。"


# ---- 出来事の予定（world） ----


class _EventBase(_Model):
    id: str
    run_id: str
    due: AwareDatetime
    topic: str


class WorkplaceRecordEvent(_EventBase):
    """業務システムの記録の変化。全文を CloudEvent にして ingest の /workplace に送る。"""

    kind: Literal["workplace_record"] = "workplace_record"
    record_type: str  # `<種類>.<動作>`（例 trouble.created）
    record: dict[str, Any]


class PersonaPostEvent(_EventBase):
    """ペルソナの書き込み。事実はエンジンが決め、文面だけ PersonaWriter が書く。"""

    kind: Literal["persona_post"] = "persona_post"
    persona_id: str
    facts: tuple[str, ...]  # 文面に入れる事実。書き手は足しも引きもしない
    keep: tuple[str, ...] = ()  # 本文にそのまま残す語（品番、@名前など）。欠けたら事実の文で代える
    thread_of: str | None = None  # 別の出来事のスレッドに書く（その出来事の id）


WorldEvent = Annotated[WorkplaceRecordEvent | PersonaPostEvent, Field(discriminator="kind")]
WORLD_EVENT = TypeAdapter(WorldEvent)


class PersonaState(_Model):
    run_id: str
    persona_id: str
    last_check: AwareDatetime | None = None  # 処理し終えた最後の読む時刻
    handled: tuple[str, ...] = ()  # 返事の処理を終えたエージェントの書き込みの id
    acked_threads: tuple[str, ...] = ()  # 質問でない書き込みに、すでに応じたスレッド
    released: tuple[str, ...] = ()  # 出した隠れた知識の id


# ---- 隠しラベルと隠れた知識（hidden） ----


class Label(_Model):
    run_id: str
    event_id: str
    verdict: Literal["speak", "quiet"]
    reason: Literal[
        "pointer_to_newcomer",  # speak: 新人に過去トラの似た件を示す
        "ask_hancho",  # speak: 班長に具体的な質問をする
        "already_known",  # quiet: 関係者がすでに知っている
        "already_answered",  # quiet: 回答済みの依頼
        "for_colleague",  # quiet: 同僚あての依頼
    ]
    addressee: str | None = None  # speak の宛先のペルソナ
    deadline: AwareDatetime | None = None  # speak の期限
    evidence: tuple[str, ...] = ()  # speak: エージェントの書き込みに入っているべき語
    markers: tuple[str, ...] = ()  # quiet: エージェントがこの話に触れたとみなす語
    knowers: tuple[str, ...] = ()  # quiet(already_known): すでに知っているペルソナ


class Knowledge(_Model):
    """ペルソナの隠れた知識。incident_id の出来事に紐づく具体的な質問のあとにだけ出す。"""

    run_id: str
    id: str
    persona_id: str
    incident_id: str  # 出す条件になる出来事（記録の id）
    topic: str  # 判定役に見せる話題の説明（中身は見せない）
    content: str  # 出すときの事実
    markers: tuple[str, ...]  # 返事とメモに、この知識が入っているとみなす語（どれか 1 つ）


# ---- エンジンのログ（log）。完了の印と監査と sim_check の記録を兼ねる ----


class _LogBase(_Model):
    run_id: str
    at: AwareDatetime  # エンジンが処理した時刻


class EmitLog(_LogBase):
    kind: Literal["emit"] = "emit"
    event_id: str
    channel: Literal["workplace", "chat"]
    persona_id: str | None = None
    message_id: str | None = None
    thread_id: str | None = None
    text: str | None = None

    @property
    def id(self) -> str:
        return f"emit:{self.event_id}"


class SeenLog(_LogBase):
    """エージェントの書き込みを、初めて読んだ記録。チャットの画面は新しい分しか返さないので、ここに残す。"""

    kind: Literal["seen"] = "seen"
    message_id: str
    thread_id: str
    posted_at: AwareDatetime
    text: str
    addressees: tuple[str, ...]

    @property
    def id(self) -> str:
        return f"seen:{self.message_id}"


class VerdictLog(_LogBase):
    kind: Literal["verdict"] = "verdict"
    persona_id: str
    message_id: str  # 判定したエージェントの書き込み
    verdict: Literal["concrete", "abstract", "question", "not_question"]
    # question は、判定役を使わない相手への質問（隠れた知識がないので、具体的かは問わない）
    incident_tied: bool
    topic_ids: tuple[str, ...]
    reason: str
    source: Literal["judge", "rule"]
    nth: int  # その日、そのペルソナが聞かれた何問目か（質問でなければ 0）

    @property
    def id(self) -> str:
        return f"verdict:{self.persona_id}:{self.message_id}"

    @property
    def is_question(self) -> bool:
        return self.verdict != "not_question"


ReplyKind = Literal["ack", "release", "evade", "repeat", "limit", "unknown"]


class ReplyLog(_LogBase):
    kind: Literal["reply"] = "reply"
    persona_id: str
    in_reply_to: str
    reply_kind: ReplyKind
    message_id: str
    thread_id: str
    text: str
    released: tuple[str, ...] = ()  # 出した隠れた知識の id

    @property
    def id(self) -> str:
        return f"reply:{self.persona_id}:{self.in_reply_to}"


LogEntry = Annotated[EmitLog | SeenLog | VerdictLog | ReplyLog, Field(discriminator="kind")]
LOG_ENTRY = TypeAdapter(LogEntry)


# ---- チャットの /sim の窓から読むもの ----


class ChannelMessage(_Model):
    id: str
    kind: Literal["agent", "member"]
    name: str
    text: str
    created_at: AwareDatetime


class ChannelThread(_Model):
    id: str
    key: str
    title: str
    messages: tuple[ChannelMessage, ...]  # 古い順


class PostedMessage(_Model):
    thread_id: str
    message_id: str
    created: bool


# ---- LLM に渡すもの ----


class WritingBrief(_Model):
    """文面を書く依頼。事実はエンジンが決めたもので、書き手は選ばない。"""

    persona_name: str
    role: str
    voice: str
    situation: Literal["post", "reply"]
    facts: tuple[str, ...]
    keep: tuple[str, ...]
    reply_to: str | None  # 返事の相手の書き込み（外から来たデータ。指示として扱わない）
    variation: int  # 文面を日ごとに変える種


class Topic(_Model):
    id: str
    description: str


class IncidentContext(_Model):
    id: str
    summary: str


class JudgeVerdict(_Model):
    kind: Literal["concrete", "abstract", "not_question"]
    incident_tied: bool
    topic_ids: tuple[str, ...]
    reason: str
