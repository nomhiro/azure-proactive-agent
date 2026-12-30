"""worker 側ツールの表。分岐ではなく、名前で引く表にする。

ハンドラーには ToolContext（memory、タイマー、チャットの読み口、投稿の入れ物）を渡す。
ツールが触れるものを、渡したものだけにする。

権限ポリシーは policy 列で、allow（worker がその場で実行する）か require_approval（実行せずに、
引数だけを検証して承認待ちにする）。require_approval のツールは、handler でなく validate を持つ。
承認が通ったあとの実行は、GitHubWriter（approvals.py）が受け持つ。
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import Any, Literal

from proactive_agent.asking import (
    MEMO_HEADER,
    NO_ASKS,
    AskDesk,
    AskRule,
    is_memo,
    looks_like_question,
    memo_quotes,
    memo_sources,
    quotes_any,
    refusal_to_ask,
)
from proactive_agent.chat import ChatReader, is_valid_thread_key, message_rows, thread_id_for
from proactive_agent.github_client import GitHubApiError
from proactive_agent.github_read import LOG_LINES_DEFAULT, LOG_LINES_MAX, MAX_LIST, GitHubReader
from proactive_agent.github_target import NO_GITHUB, GitHubScope, mentions_in
from proactive_agent.memory import Memory, MemoryAccessError, MemoryScope
from proactive_agent.timer_service import TimerError, TimerService
from proactive_agent.tool_schemas import TOOL_SCHEMAS
from proactive_agent.turns import ToolCall
from proactive_agent.workplace_read import (
    DEFAULT_SEARCH,
    DEFAULT_TROUBLES,
    KIND_TROUBLE,
    MAX_SEARCH,
    MAX_TROUBLES,
    RecordNotFound,
    WorkplaceReader,
)

MAX_POSTS_PER_RUN = 10
MAX_POST_CHARS = 4000
MAX_COMMENT_CHARS = 4000
MAX_ASSIGNEES = 10
MAX_GATED_PER_TURN = 5  # 1ターンに承認待ちにできる呼び出しの数
MAX_ISSUE_NUMBER = 10**9
MAX_GITHUB_ID = 2**53  # workflow run の ID は 11 桁ある（A2 の実機で、番号の上限に阻まれた）
GITHUB_LOGIN = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})$")
DEFAULT_THREAD_LIST = 10
MAX_THREAD_LIST = 30
READ_THREAD_LIMIT = 20  # read_thread が返す最近の書き込みの数
MAX_QUESTION_CHARS = 200
TODAY_ASKS_SCAN = 200  # その日の質問を数えるために読む、エージェントの書き込みの数
_WORD = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]+")


class ToolArgumentError(Exception):
    """モデルが渡した引数が定義に合わない。モデルに理由を返して直させる。"""


@dataclass(frozen=True)
class Post:
    thread_key: str
    text: str


@dataclass
class PostBuffer:
    """run の間に溜める投稿。run が成功したときだけ、worker が outbox に書く。"""

    posts: list[Post] = field(default_factory=list)

    def add(self, thread_key: str, text: str) -> None:
        if not is_valid_thread_key(thread_key):
            raise ToolArgumentError(
                "thread_key は小文字の英数字とハイフンの 1 から 64 文字で、英数字で始める"
                "（例: ci-checkout-web-main）"
            )
        text = text.strip()
        if not text or len(text) > MAX_POST_CHARS:
            raise ToolArgumentError(f"text は 1 から {MAX_POST_CHARS} 文字")
        if len(self.posts) >= MAX_POSTS_PER_RUN:
            raise ToolArgumentError(f"1 回の run で投稿できるのは {MAX_POSTS_PER_RUN} 件まで")
        self.posts.append(Post(thread_key, text))


@dataclass(frozen=True)
class ToolContext:
    """1回の run の間、ツールが使えるもの。範囲（テナントとプロジェクト）は memory が持つ。"""

    memory: Memory
    timers: TimerService
    chat: ChatReader
    posts: PostBuffer
    # このプロジェクトの GitHub の範囲（担当の repo、sim か live か、許可したログイン）。
    # GitHub への呼び出し（書き込みも読み取りも）の対象はここだけ
    github: GitHubScope = NO_GITHUB
    # GitHub を読むもの（live の設定があるときだけ）。使えるのは、github が live のプロジェクトだけ
    github_reader: GitHubReader | None = None
    # 模擬の職場の記録を読むもの。担当に workplace があるプロジェクトだけにある（None は読めない）。
    # 読める職場は、その担当の workplaces だけ
    workplace: WorkplaceReader | None = None
    # 人に質問してよい数と時刻。決まりのないプロジェクトでは空
    asks: AskDesk = NO_ASKS

    @property
    def scope(self) -> MemoryScope:
        return self.memory.scope


Handler = Callable[[ToolContext, dict[str, Any]], str]
# 承認待ちにする前の検証。通れば実行する引数（正規化したもの）を返し、通らなければ ToolArgumentError
Validator = Callable[[ToolContext, dict[str, Any]], dict[str, Any]]
Policy = Literal["allow", "require_approval"]


@dataclass(frozen=True)
class ToolSpec:
    name: str
    schema: dict[str, Any]
    policy: Policy = "allow"
    handler: Handler | None = None  # allow のツールだけ
    validate: Validator | None = None  # require_approval のツールだけ

    def __post_init__(self) -> None:
        if self.policy == "allow" and (self.handler is None or self.validate is not None):
            raise ValueError(f"{self.name}: allow のツールには handler だけを持たせる")
        if self.policy == "require_approval" and (
            self.handler is not None or self.validate is None
        ):
            raise ValueError(f"{self.name}: require_approval のツールには validate だけを持たせる")


def _string_arg(args: dict[str, Any], key: str, *, default: str | None = None) -> str:
    value = args.get(key, default)
    if not isinstance(value, str):
        raise ToolArgumentError(f"{key} は文字列で指定する")
    return value


def _memory_read(ctx: ToolContext, args: dict[str, Any]) -> str:
    path = _string_arg(args, "path")
    content = ctx.memory.read(path)
    if content is None:
        raise ToolArgumentError(f"{path} はない")
    return content


def _memory_list(ctx: ToolContext, args: dict[str, Any]) -> str:
    return json.dumps(ctx.memory.list(_string_arg(args, "prefix", default="")))


def _memory_write(ctx: ToolContext, args: dict[str, Any]) -> str:
    path = _string_arg(args, "path")
    ctx.memory.write(path, _string_arg(args, "content"))
    return f"{path} を書いた"


def _followup_set(ctx: ToolContext, args: dict[str, Any]) -> str:
    try:
        due_at = datetime.fromisoformat(_string_arg(args, "due_at"))
    except ValueError as e:
        raise ToolArgumentError("due_at が ISO 8601 の日時として読めない") from e
    timer = ctx.timers.set_followup(
        ctx.scope.tenant_id, ctx.scope.project_id, due_at, _string_arg(args, "note")
    )
    return json.dumps({"timer_id": timer.id, "due_at": _iso(timer.armed_due_at)})


def _followup_cancel(ctx: ToolContext, args: dict[str, Any]) -> str:
    timer_id = _string_arg(args, "timer_id")
    ctx.timers.cancel_followup(ctx.scope.project_id, timer_id)
    return f"{timer_id} を取り消した"


def _followup_list(ctx: ToolContext, args: dict[str, Any]) -> str:
    return json.dumps(
        [
            {"timer_id": t.id, "due_at": _iso(t.armed_due_at), "note": t.note}
            for t in ctx.timers.list_followups(ctx.scope.project_id)
        ],
        ensure_ascii=False,
    )


def _post_message(ctx: ToolContext, args: dict[str, Any]) -> str:
    thread_key, text = _string_arg(args, "thread_key"), _string_arg(args, "text")
    _refuse_question_to_limited_member(ctx, thread_key, text)
    if is_memo(text):
        _check_memo(ctx, text)
    return _queue_post(ctx, thread_key, text)


def _queue_post(ctx: ToolContext, thread_key: str, text: str) -> str:
    ctx.posts.add(thread_key, text)
    return f"キューに入れた（この run で {len(ctx.posts.posts)} 件目。run が成功したあとに届く）"


def _refuse_question_to_limited_member(ctx: ToolContext, thread_key: str, text: str) -> None:
    """質問の数と時刻に決まりがある人への質問は、ask_member だけで書かせる。

    宛先は charter と同じ決まりで読む。`@呼び名` があればその人、なければスレッドを始めた人。
    """
    if not ctx.asks.rules or not looks_like_question(text):
        return
    rule = next((r for r in ctx.asks.rules if r.mentioned_in(text)), None)
    if rule is None and "@" not in text and is_valid_thread_key(thread_key):
        project_id = ctx.scope.project_id
        thread = ctx.chat.get_thread(project_id, thread_id_for(project_id, thread_key))
        starter = thread.created_by.id if thread else None
        rule = next((r for r in ctx.asks.rules if r.member_id == starter), None)
    if rule is not None:
        raise ToolArgumentError(
            f"{rule.handles[0]}への質問は post_message では書けない。ask_member を使う"
        )


def _check_memo(ctx: ToolContext, text: str) -> None:
    """勘所メモは、出どころの ID が全部実在し、本人の言葉がそのまま引いてあるときだけ書ける。"""
    if not text.lstrip().startswith(MEMO_HEADER):
        raise ToolArgumentError(f"勘所メモの 1 行めは {MEMO_HEADER} にする")
    sources = memo_sources(text)
    if not sources:
        raise ToolArgumentError("勘所メモの最後に「出どころ: <ID>, <ID>」の行がない")
    messages, unknown = [], []
    for source in dict.fromkeys(sources):
        message = ctx.chat.get_message(ctx.scope.project_id, source)
        if message is not None:
            messages.append(message)
        elif ctx.workplace is None or ctx.workplace.find(source) is None:
            unknown.append(source)
    if unknown:
        raise ToolArgumentError(
            f"出どころの {', '.join(unknown)} は、書き込みの ID でも記録の ID でもない。"
            "品番や説明は出どころに書かず、実在する ID だけにする"
        )
    said = [m.text for m in messages if m.author.kind == "member"]
    if not said:
        raise ToolArgumentError("出どころに、答えてくれた人の書き込みの ID（cm- で始まる）がない")
    if not quotes_any(memo_quotes(text), said):
        raise ToolArgumentError(
            "出どころの書き込みにある本人の言葉を、言い換えずに「」で引く（時刻、量、条件など）"
        )


def _asked_today(ctx: ToolContext, rule: AskRule) -> int:
    """その人に今日聞いた数。この run の再配信で、自分の前の書き込みを数えない。"""
    project_id, desk = ctx.scope.project_id, ctx.asks
    stored = ctx.chat.agent_messages_since(project_id, desk.midnight(), TODAY_ASKS_SCAN)
    earlier = [m.text for m in stored if m.run_id != desk.run_id]
    return sum(rule.is_question(t) for t in (*earlier, *(p.text for p in ctx.posts.posts)))


def _ask_member(ctx: ToolContext, args: dict[str, Any]) -> str:
    if not ctx.asks.rules:
        raise ToolArgumentError("このプロジェクトでは ask_member を使わない。post_message で聞く")
    handle = _string_arg(args, "member")
    rule = ctx.asks.rule_for(handle)
    if rule is None:
        known = ", ".join(r.handles[0] for r in ctx.asks.rules)
        raise ToolArgumentError(f"ask_member で聞ける相手は {known} だけ")
    refusal = refusal_to_ask(rule, _asked_today(ctx, rule), ctx.asks.now())
    if refusal:
        raise ToolArgumentError(refusal)
    incident_id = _string_arg(args, "incident_id").strip()
    record = ctx.workplace.find(incident_id) if ctx.workplace else None
    if record is None or record.kind != KIND_TROUBLE:
        raise ToolArgumentError(
            f"incident_id {incident_id!r} は不具合連絡の ID ではない。過去トラや品番ではなく、"
            "いま聞きたい不具合連絡の ID を workplace_list_troubles で確かめて入れる"
        )
    question = _string_arg(args, "question").strip()
    if not question or len(question) > MAX_QUESTION_CHARS or "\n" in question:
        raise ToolArgumentError(f"question は 1 行で、1 から {MAX_QUESTION_CHARS} 文字")
    if "@" in question:
        raise ToolArgumentError("question に @ は書かない。宛先は worker が付ける")
    others = [
        word
        for word in dict.fromkeys(_WORD.findall(question))
        if word != incident_id and ctx.workplace and ctx.workplace.find(word)
    ]
    if others:
        raise ToolArgumentError(
            f"question に別の記録の ID（{', '.join(others)}）を書かない。"
            f"{incident_id} のこととして聞く"
        )
    return _queue_post(ctx, _string_arg(args, "thread_key"), rule.compose(incident_id, question))


def _list_threads(ctx: ToolContext, args: dict[str, Any]) -> str:
    limit = args.get("limit", DEFAULT_THREAD_LIST)
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_THREAD_LIST:
        raise ToolArgumentError(f"limit は 1 から {MAX_THREAD_LIST} の整数で指定する")
    threads = ctx.chat.recent_threads(ctx.scope.project_id, limit)
    return json.dumps(
        [
            {"key": t.key, "title": t.title, "last_message_at": _iso(t.last_message_at)}
            for t in threads
        ],
        ensure_ascii=False,
    )


def _read_thread(ctx: ToolContext, args: dict[str, Any]) -> str:
    key = _string_arg(args, "thread_key")
    if not is_valid_thread_key(key):
        raise ToolArgumentError("thread_key は ^[a-z0-9][a-z0-9-]{0,63}$ の形にする")
    project_id = ctx.scope.project_id
    messages = ctx.chat.recent_messages(
        project_id, thread_id_for(project_id, key), READ_THREAD_LIMIT
    )
    if not messages:
        raise ToolArgumentError(
            f"thread_key={key} のスレッドはない。list_threads で key を確かめる"
        )
    return json.dumps(message_rows(messages), ensure_ascii=False)


def _iso(value: datetime | None) -> str | None:
    return value.astimezone(UTC).isoformat(timespec="seconds") if value else None


def _github_repo(ctx: ToolContext, args: dict[str, Any]) -> str:
    """repo。このプロジェクトの担当にあるものだけ。"""
    repo = _string_arg(args, "repo")
    if repo not in ctx.github.repos:
        known = ", ".join(sorted(ctx.github.repos)) or "（なし）"
        raise ToolArgumentError(f"repo {repo!r} はこのプロジェクトの担当ではない。担当: {known}")
    return repo


def _github_number(args: dict[str, Any]) -> int:
    number = args.get("number")
    if (
        isinstance(number, bool)
        or not isinstance(number, int)
        or not 1 <= number <= MAX_ISSUE_NUMBER
    ):
        raise ToolArgumentError("number は 1 以上の整数で指定する")
    return number


def _github_target(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    """書き込みの対象（repo と番号）。sim でも live でも、担当の repo だけ。"""
    refusal = ctx.github.refusal_for_write()
    if refusal:
        raise ToolArgumentError(refusal)
    return {"repo": _github_repo(ctx, args), "number": _github_number(args)}


def _live_github_repo(ctx: ToolContext, args: dict[str, Any]) -> str:
    """GitHub を読むツールが、呼び出しの前に必ず通る。sim のプロジェクトでは GitHub を呼ばせない。

    GitHub の読み取りのツールは、repo をここで受け取ってから、本物の GitHub を呼ぶ。
    """
    refusal = ctx.github.refusal_for_read()
    if refusal:
        raise ToolArgumentError(refusal)
    return _github_repo(ctx, args)


_REF = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,99}$")
_ISO_TIME = re.compile(r"^\d{4}-\d{2}-\d{2}T[\d:.]+(Z|[+-]\d{2}:\d{2})$")
_LABELS = re.compile(r"^[^,\n]{1,50}(,[^,\n]{1,50}){0,4}$")
_STATES = ("open", "closed", "all")


def _read(ctx: ToolContext, args: dict[str, Any]) -> tuple[str, GitHubReader]:
    repo = _live_github_repo(ctx, args)
    if ctx.github_reader is None:  # live_ready なのに読み手がない。worker の組み立ての誤り
        raise ToolArgumentError("GitHub の読み取りの設定がない。人に知らせる")
    return repo, ctx.github_reader


def _enum_arg(args: dict[str, Any], key: str, allowed: tuple[str, ...], default: str) -> str:
    value = _string_arg(args, key, default=default)
    if value not in allowed:
        raise ToolArgumentError(f"{key} は {', '.join(allowed)} のどれか")
    return value


def _limit_arg(args: dict[str, Any], default: int = 15, maximum: int = MAX_LIST) -> int:
    limit = args.get("limit", default)
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= maximum:
        raise ToolArgumentError(f"limit は 1 から {maximum} の整数で指定する")
    return limit


def _ref_arg(args: dict[str, Any], key: str, *, required: bool = False) -> str:
    value = _string_arg(args, key, default="")
    if not value and not required:
        return ""
    if not _REF.fullmatch(value) or ".." in value:
        raise ToolArgumentError(f"{key} は英数字と . _ / - の 1 から 100 文字で指定する")
    return value


def _positive_int(args: dict[str, Any], key: str, maximum: int = MAX_ISSUE_NUMBER) -> int:
    value = args.get(key)
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= maximum:
        raise ToolArgumentError(f"{key} は 1 以上の整数で指定する")
    return value


def _github_read_call(fetch: Callable[[], str]) -> str:
    """読み取りの失敗のうち、対象がない・引数が通らないものは、モデルに理由を返す。
    それ以外（権限、一時的な失敗）は例外のまま上げて、run をやり直す。"""
    try:
        return fetch()
    except GitHubApiError as e:
        if e.is_bad_request:
            raise ToolArgumentError(f"GitHub が断った（HTTP {e.status}: {e.message}）") from None
        raise


def _github_list_pulls(ctx: ToolContext, args: dict[str, Any]) -> str:
    repo, reader = _read(ctx, args)
    state = _enum_arg(args, "state", _STATES, "open")
    return _github_read_call(lambda: reader.list_pulls(repo, state, _limit_arg(args)))


def _github_get_pull(ctx: ToolContext, args: dict[str, Any]) -> str:
    repo, reader = _read(ctx, args)
    number = _positive_int(args, "number")
    return _github_read_call(lambda: reader.get_pull(repo, number))


def _github_list_issues(ctx: ToolContext, args: dict[str, Any]) -> str:
    repo, reader = _read(ctx, args)
    state = _enum_arg(args, "state", _STATES, "open")
    labels = _string_arg(args, "labels", default="")
    if labels and not _LABELS.fullmatch(labels):
        raise ToolArgumentError("labels はカンマ区切りのラベル名（5 つまで）で指定する")
    return _github_read_call(lambda: reader.list_issues(repo, state, labels, _limit_arg(args)))


def _github_get_issue(ctx: ToolContext, args: dict[str, Any]) -> str:
    repo, reader = _read(ctx, args)
    number = _positive_int(args, "number")
    return _github_read_call(lambda: reader.get_issue(repo, number))


def _github_list_workflow_runs(ctx: ToolContext, args: dict[str, Any]) -> str:
    repo, reader = _read(ctx, args)
    branch = _ref_arg(args, "branch")
    status = _string_arg(args, "status", default="")
    if status and not re.fullmatch(r"[a-z_]{1,30}", status):
        raise ToolArgumentError("status は英小文字と _ の名前（failure、success など）")
    return _github_read_call(
        lambda: reader.list_workflow_runs(repo, branch, status, _limit_arg(args, 10))
    )


def _github_get_workflow_run(ctx: ToolContext, args: dict[str, Any]) -> str:
    repo, reader = _read(ctx, args)
    run_id = _positive_int(args, "run_id", MAX_GITHUB_ID)
    lines = args.get("log_lines", LOG_LINES_DEFAULT)
    if isinstance(lines, bool) or not isinstance(lines, int) or not 1 <= lines <= LOG_LINES_MAX:
        raise ToolArgumentError(f"log_lines は 1 から {LOG_LINES_MAX} の整数で指定する")
    return _github_read_call(lambda: reader.get_workflow_run(repo, run_id, lines))


def _github_recent_commits(ctx: ToolContext, args: dict[str, Any]) -> str:
    repo, reader = _read(ctx, args)
    ref = _ref_arg(args, "ref")
    path = _string_arg(args, "path", default="")
    if len(path) > 200 or ".." in path.split("/"):
        raise ToolArgumentError("path は 200 文字までの、.. を含まないパスで指定する")
    since = _string_arg(args, "since", default="")
    if since and not _ISO_TIME.fullmatch(since):
        raise ToolArgumentError("since は時刻のオフセットつきの ISO 8601 で指定する")
    return _github_read_call(
        lambda: reader.recent_commits(repo, ref, path, since, _limit_arg(args))
    )


def _github_get_commit(ctx: ToolContext, args: dict[str, Any]) -> str:
    repo, reader = _read(ctx, args)
    ref = _ref_arg(args, "ref", required=True)
    return _github_read_call(lambda: reader.get_commit(repo, ref))


def _workplace_reader(ctx: ToolContext, args: dict[str, Any]) -> tuple[str, WorkplaceReader]:
    """職場の記録を読むツールが、読む前に必ず通る。職場の担当がないプロジェクトは断る。

    職場は、このプロジェクトの担当にあるものだけ。1 つだけなら、書かなくてもそれになる。
    """
    reader = ctx.workplace
    if reader is None:
        raise ToolArgumentError(
            "このプロジェクトは模擬の職場（workplace）の担当ではないので、職場の記録は読めない。"
            "職場のツールを、このプロジェクトでは繰り返し呼ばない"
        )
    known = ", ".join(sorted(reader.workplaces)) or "（なし）"
    workplace = _string_arg(args, "workplace", default="")
    if not workplace and len(reader.workplaces) == 1:
        workplace = next(iter(reader.workplaces))
    if workplace not in reader.workplaces:
        raise ToolArgumentError(
            f"workplace {workplace!r} はこのプロジェクトの担当ではない。担当: {known}"
        )
    return workplace, reader


_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_STATUS = re.compile(r"^[A-Za-z0-9_-]{1,30}$")
_QUERY_CHARS = 200
_KEY_CHARS = 100


def _text_filter(args: dict[str, Any], key: str, limit: int) -> str:
    value = _string_arg(args, key, default="").strip()
    if len(value) > limit or "\n" in value:
        raise ToolArgumentError(f"{key} は {limit} 文字までの 1 行で指定する")
    return value


def _date_arg(args: dict[str, Any], key: str) -> date | None:
    value = _string_arg(args, key, default="")
    if not value:
        return None
    try:
        if _DATE.fullmatch(value):
            return date.fromisoformat(value)
    except ValueError:
        pass
    raise ToolArgumentError(f"{key} は YYYY-MM-DD の日付で指定する")


def _workplace_search_past_cases(ctx: ToolContext, args: dict[str, Any]) -> str:
    workplace, reader = _workplace_reader(ctx, args)
    query = _text_filter(args, "query", _QUERY_CHARS)
    part_no = _text_filter(args, "part_no", _KEY_CHARS)
    tag = _text_filter(args, "tag", _KEY_CHARS)
    if not (query or part_no or tag):
        raise ToolArgumentError("query、part_no、tag のどれかを指定する")
    limit = _limit_arg(args, DEFAULT_SEARCH, MAX_SEARCH)
    return reader.search_past_cases(workplace, query, part_no, tag, limit)


def _workplace_get_document(ctx: ToolContext, args: dict[str, Any]) -> str:
    workplace, reader = _workplace_reader(ctx, args)
    doc_id = _text_filter(args, "id", _KEY_CHARS)
    if not doc_id:
        raise ToolArgumentError("id を指定する")
    try:
        return reader.get_document(workplace, doc_id)
    except RecordNotFound as e:
        raise ToolArgumentError(str(e)) from None


def _workplace_list_troubles(ctx: ToolContext, args: dict[str, Any]) -> str:
    workplace, reader = _workplace_reader(ctx, args)
    status = _string_arg(args, "status", default="")
    if status and not _STATUS.fullmatch(status):
        raise ToolArgumentError("status は英数字と _ - の 1 から 30 文字で指定する（open など）")
    since = _date_arg(args, "since")
    until = _date_arg(args, "until")
    if since and until and since > until:
        raise ToolArgumentError("since は until より前の日付にする")
    limit = _limit_arg(args, DEFAULT_TROUBLES, MAX_TROUBLES)
    return reader.list_troubles(workplace, status, since, until, limit)


def _check_logins(ctx: ToolContext, logins: list[str]) -> None:
    """本物の人に通知が届く前に、許可していないログインを止める（カードを作らない）。"""
    problem = ctx.github.login_problem(logins)
    if problem:
        raise ToolArgumentError(problem)


def _validate_github_comment(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    target = _github_target(ctx, args)
    body = _string_arg(args, "body").strip()
    if not body or len(body) > MAX_COMMENT_CHARS:
        raise ToolArgumentError(f"body は 1 から {MAX_COMMENT_CHARS} 文字")
    _check_logins(ctx, mentions_in(body))
    return {**target, "body": body}


def _validate_github_set_assignees(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    target = _github_target(ctx, args)
    assignees = args.get("assignees")
    if (
        not isinstance(assignees, list)
        or not 1 <= len(assignees) <= MAX_ASSIGNEES
        or not all(isinstance(a, str) and GITHUB_LOGIN.fullmatch(a) for a in assignees)
        or len(set(assignees)) != len(assignees)
    ):
        raise ToolArgumentError(
            "assignees は GitHub のログイン名（英数字とハイフン）の配列で、"
            f"1 から {MAX_ASSIGNEES} 件、重複なし"
        )
    _check_logins(ctx, assignees)
    return {**target, "assignees": assignees}


_HANDLERS: dict[str, Handler] = {
    "memory_read": _memory_read,
    "memory_list": _memory_list,
    "memory_write": _memory_write,
    "followup_set": _followup_set,
    "followup_cancel": _followup_cancel,
    "followup_list": _followup_list,
    "post_message": _post_message,
    "ask_member": _ask_member,
    "list_threads": _list_threads,
    "read_thread": _read_thread,
    "github_list_pulls": _github_list_pulls,
    "github_get_pull": _github_get_pull,
    "github_list_issues": _github_list_issues,
    "github_get_issue": _github_get_issue,
    "github_list_workflow_runs": _github_list_workflow_runs,
    "github_get_workflow_run": _github_get_workflow_run,
    "github_recent_commits": _github_recent_commits,
    "github_get_commit": _github_get_commit,
    "workplace_search_past_cases": _workplace_search_past_cases,
    "workplace_get_document": _workplace_get_document,
    "workplace_list_troubles": _workplace_list_troubles,
}

_VALIDATORS: dict[str, Validator] = {
    "github_comment": _validate_github_comment,
    "github_set_assignees": _validate_github_set_assignees,
}

TOOLS: dict[str, ToolSpec] = {
    **{name: ToolSpec(name, TOOL_SCHEMAS[name], handler=h) for name, h in _HANDLERS.items()},
    **{
        name: ToolSpec(name, TOOL_SCHEMAS[name], "require_approval", validate=v)
        for name, v in _VALIDATORS.items()
    },
}
GATED_TOOLS = frozenset(name for name, spec in TOOLS.items() if spec.policy == "require_approval")


@dataclass(frozen=True)
class PreparedCall:
    """検証を通った、承認待ちの呼び出し。arguments は正規化した JSON で、実行するのはこれ。"""

    call_id: str
    tool: str
    arguments: str
    thread_key: str


def prepare_gated(call: ToolCall, ctx: ToolContext) -> PreparedCall | str:
    """require_approval のツールの引数を検証する。通れば PreparedCall、通らなければモデルに返す
    エラーの文字列（承認カードは作らない）。"""
    spec = TOOLS[call.name]
    assert spec.validate is not None
    try:
        args = json.loads(call.arguments)
        if not isinstance(args, dict):
            raise ToolArgumentError("引数は JSON のオブジェクトで指定する")
        thread_key = _string_arg(args, "thread_key")
        if not is_valid_thread_key(thread_key):
            raise ToolArgumentError(
                "thread_key は小文字の英数字とハイフンの 1 から 64 文字で、英数字で始める"
            )
        normalized = spec.validate(ctx, args)
    except json.JSONDecodeError:
        return "Error: 引数が JSON として読めない"
    except ToolArgumentError as e:
        return f"Error: {e}"
    arguments = json.dumps(normalized, ensure_ascii=False, sort_keys=True)
    return PreparedCall(call.call_id, call.name, arguments, thread_key)


def execute(call: ToolCall, ctx: ToolContext) -> str:
    """ツールを実行して、function_call_output に入れる文字列を返す。

    モデルの入力が悪いときの失敗は、理由を文字列にして返し、モデルに直させる。
    Blob や Cosmos DB に届かないなどの失敗は例外のまま上げる（run をやり直す）。
    """
    spec = TOOLS.get(call.name)
    if spec is None:
        return f"Error: 未知のツール {call.name}"
    if spec.handler is None:
        raise ValueError(f"{call.name} は承認が要るツール。prepare_gated で扱う")
    try:
        args = json.loads(call.arguments)
        if not isinstance(args, dict):
            raise ToolArgumentError("引数は JSON のオブジェクトで指定する")
        return spec.handler(ctx, args)
    except json.JSONDecodeError:
        return "Error: 引数が JSON として読めない"
    except (ToolArgumentError, MemoryAccessError, TimerError) as e:
        return f"Error: {e}"
