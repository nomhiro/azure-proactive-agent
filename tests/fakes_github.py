"""GitHub の REST の偽物（httpx.MockTransport）。本物の GitHubClient、LiveGitHubWriter を通す。"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta

import httpx
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

REPO = "nomhiro/proactive-agent-demo"
BOT = "proagent-write-nomhiro[bot]"
SIGNED_LOG_URL = "https://logs.example.test/signed/abc?sig=SIGNED-SECRET"
NOW_EPOCH = datetime(2026, 12, 13, 9, 0, tzinfo=UTC).timestamp()


def make_pem() -> str:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.TraditionalOpenSSL,
        serialization.NoEncryption(),
    ).decode()


class Clock:
    def __init__(self, now: float = NOW_EPOCH) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


class GitHubServer:
    """installation、token、Issue のコメントと担当者、ジョブのログ。呼び出しを全部記録する。"""

    def __init__(self, clock: Clock | None = None, author: str = BOT, repo: str = REPO) -> None:
        self.repo_name = repo
        self.repo = re.escape(repo)
        self.clock = clock or Clock()
        self.author = author  # この token で作ったコメントの作者
        self.requests: list[httpx.Request] = []
        self.token_count = 0
        self.token_lifetime = timedelta(hours=1)
        self.comments: dict[int, list[dict]] = {}
        self.assignees: dict[int, list[str]] = {}
        self.assignable = {"nomhiro"}
        self.failures: dict[tuple[str, str], list[int]] = {}  # (METHOD, 末尾) -> 返す状態の列
        self.log_text = "log"
        self.token_bodies: list[dict] = []
        self.revoked: set[str] = set()
        self._next_comment_id = 1000

    # ---- 見る ----

    def calls(self, method: str, suffix: str) -> list[httpx.Request]:
        return [r for r in self.requests if r.method == method and r.url.path.endswith(suffix)]

    def seed_comment(self, number: int, body: str, login: str, kind: str = "User") -> dict:
        comment = {
            "id": self._next_comment_id,
            "body": body,
            "user": {"login": login, "type": kind},
            "html_url": f"https://github.com/{self.repo_name}/issues/{number}#issuecomment-{self._next_comment_id}",
        }
        self._next_comment_id += 1
        self.comments.setdefault(number, []).append(comment)
        return comment

    # ---- 応答 ----

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        url, method = request.url, request.method
        key = (method, url.path.rsplit("/", 1)[-1])
        queued = self.failures.get(key)
        if queued:
            status = queued.pop(0)
            return httpx.Response(status, json={"message": f"injected {status}"})
        if url.host == "logs.example.test":
            return httpx.Response(200, text=self.log_text)
        auth = request.headers.get("authorization", "")
        if re.fullmatch(rf"/repos/{self.repo}/installation", url.path):
            return httpx.Response(200, json={"id": 42})
        if url.path == "/app/installations/42/access_tokens":
            self.token_count += 1
            self.token_bodies.append(json.loads(request.content))
            expires = datetime.fromtimestamp(self.clock.now, UTC) + self.token_lifetime
            return httpx.Response(
                201,
                json={
                    "token": f"ghs_TOKEN{self.token_count}",
                    "expires_at": expires.strftime("%Y-%m-%dT%H:%M:%SZ"),
                },
            )
        if auth.removeprefix("Bearer ") in self.revoked or not auth.startswith("Bearer ghs_"):
            return httpx.Response(401, json={"message": "Bad credentials"})
        return self._repo_call(request)

    def _repo_call(self, request: httpx.Request) -> httpx.Response:
        path, method = request.url.path, request.method
        if m := re.fullmatch(rf"/repos/{self.repo}/issues/(\d+)/comments", path):
            number = int(m[1])
            if method == "GET":
                per_page = int(request.url.params.get("per_page", 30))
                page = int(request.url.params.get("page", 1))
                items = self.comments.get(number, [])
                return httpx.Response(200, json=items[(page - 1) * per_page : page * per_page])
            body = json.loads(request.content)["body"]
            return httpx.Response(201, json=self.seed_comment(number, body, self.author, "Bot"))
        if m := re.fullmatch(rf"/repos/{self.repo}/issues/(\d+)/assignees", path):
            number = int(m[1])
            asked = json.loads(request.content)["assignees"]
            current = self.assignees.setdefault(number, [])
            for login in asked:
                if login in self.assignable and login not in current:
                    current.append(login)
            return httpx.Response(
                201, json={"number": number, "assignees": [{"login": login} for login in current]}
            )
        if m := re.fullmatch(rf"/repos/{self.repo}/actions/jobs/(\d+)/logs", path):
            return httpx.Response(302, headers={"location": SIGNED_LOG_URL})
        return httpx.Response(404, json={"message": "Not Found"})


def server_transport(server: GitHubServer) -> httpx.MockTransport:
    return httpx.MockTransport(server)
