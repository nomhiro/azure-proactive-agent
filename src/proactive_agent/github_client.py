"""GitHub App の installation token を取って、REST を呼ぶ（設計書 20章）。

App は2つある（読み取り用、書き込み用）。それぞれ別の `GitHubClient` を持つ。秘密鍵は Key Vault
（kva-）から、token が要るときに読んでメモリだけに置く。token はログにも例外にも出さない。

- App の JWT で `GET /repos/{repo}/installation` を呼び、installation の ID を引く（覚える）
- App の JWT で `POST /app/installations/{id}/access_tokens` を呼び、その repo だけの token を得る。
  token は有効期限の少し前まで覚える（有効 1 時間）
- 401 が返ったら token を捨てて、1 回だけ取り直す
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from datetime import datetime
from typing import Any
from urllib.parse import quote

import httpx

from proactive_agent.github_app import API, API_VERSION, app_jwt

# token の期限のこの秒数前になったら、取り直す。呼び出しの途中で切れないようにする
TOKEN_MARGIN_SECONDS = 300
HTTP_TIMEOUT_SECONDS = 30


class GitHubApiError(Exception):
    """GitHub が返した失敗。message は GitHub の `message` だけで、token も URL も入れない。"""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(f"GitHub が HTTP {status}: {message}")
        self.status = status
        self.message = message

    @property
    def is_bad_request(self) -> bool:
        """対象がない、または引数が通らない（直しても同じ結果になる）。モデルや承認者に返す失敗。"""
        return self.status in (404, 410, 422)


def _message_of(response: httpx.Response) -> str:
    try:
        body = response.json()
    except ValueError:
        return "(本文なし)"
    message = body.get("message") if isinstance(body, dict) else None
    return str(message)[:200] if message else "(message なし)"


def _raise_for(response: httpx.Response) -> None:
    if response.status_code >= 400:
        raise GitHubApiError(response.status_code, _message_of(response))


def _headers(token: str) -> dict[str, str]:
    return {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": API_VERSION,
        "Authorization": f"Bearer {token}",
    }


class InstallationTokens:
    """App 1つの、repo ごとの installation token。期限まで覚える。"""

    def __init__(
        self,
        http: httpx.Client,
        app_id: int,
        load_pem: Callable[[], str],
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._http = http
        self._app_id = app_id
        self._load_pem = load_pem
        self._clock = clock
        self._installations: dict[str, int] = {}
        self._tokens: dict[str, tuple[float, str]] = {}  # repo -> (期限の epoch 秒, token)
        self._lock = threading.Lock()

    def token_for(self, repo: str) -> str:
        with self._lock:
            cached = self._tokens.get(repo)
            if cached and self._clock() < cached[0] - TOKEN_MARGIN_SECONDS:
                return cached[1]
            expires, token = self._mint(repo)
            self._tokens[repo] = (expires, token)
            return token

    def forget(self, repo: str) -> None:
        with self._lock:
            self._tokens.pop(repo, None)

    def _jwt(self) -> str:
        return app_jwt(self._app_id, self._load_pem(), now=self._clock())

    def _mint(self, repo: str) -> tuple[float, str]:
        jwt_token = self._jwt()
        installation = self._installations.get(repo)
        if installation is None:
            found = self._http.get(f"{API}/repos/{repo}/installation", headers=_headers(jwt_token))
            _raise_for(found)
            installation = int(found.json()["id"])
            self._installations[repo] = installation
        name = repo.partition("/")[2]
        issued = self._http.post(
            f"{API}/app/installations/{installation}/access_tokens",
            headers=_headers(jwt_token),
            json={"repositories": [name]},  # この repo だけに絞る（App の権限は超えられない）
        )
        _raise_for(issued)
        body = issued.json()
        expires = datetime.fromisoformat(body["expires_at"].replace("Z", "+00:00")).timestamp()
        return expires, str(body["token"])


class GitHubClient:
    """1つの App として、担当 repo の REST を呼ぶ。path は `/repos/{repo}` より後ろ。"""

    def __init__(self, http: httpx.Client, tokens: InstallationTokens) -> None:
        self._http = http
        self._tokens = tokens

    def get(self, repo: str, path: str, params: dict[str, Any] | None = None) -> Any:
        return self._call(repo, "GET", path, params=params).json()

    def get_all_pages(
        self, repo: str, path: str, params: dict[str, Any], *, max_pages: int
    ) -> list[Any]:
        """配列を返す一覧を、100 件ずつ最後まで読む。max_pages を超えるときは例外にする
        （全部を見たと言えないまま、見つからなかったと答えないため）。"""
        items: list[Any] = []
        for page in range(1, max_pages + 1):
            batch = self.get(repo, path, {**params, "per_page": 100, "page": page})
            items.extend(batch)
            if len(batch) < 100:
                return items
        raise GitHubApiError(0, f"{path} が {max_pages * 100} 件を超えている。全部は読めない")

    def post(self, repo: str, path: str, body: dict[str, Any]) -> Any:
        return self._call(repo, "POST", path, json=body).json()

    def job_log(self, repo: str, job_id: int) -> str:
        """ジョブのログ。GitHub は署名つきの URL へ 302 で返す。URL には認証の鍵を送らず、
        URL は例外にもログにも出さない。"""
        first = self._call(repo, "GET", f"/actions/jobs/{job_id}/logs", follow_redirects=False)
        if first.status_code != 302 or not first.headers.get("location"):
            return first.text
        location = first.headers["location"]
        try:
            second = self._http.get(location, timeout=HTTP_TIMEOUT_SECONDS)
        except httpx.HTTPError as e:
            raise GitHubApiError(0, f"ログの取得に失敗した（{type(e).__name__}）") from None
        if second.status_code >= 400:
            raise GitHubApiError(second.status_code, "ログの取得に失敗した")
        return second.text

    def _call(self, repo: str, method: str, path: str, **kwargs: Any) -> httpx.Response:
        url = f"{API}/repos/{repo}{path}"
        for attempt in (1, 2):
            response = self._http.request(
                method, url, headers=_headers(self._tokens.token_for(repo)), **kwargs
            )
            if response.status_code == 401 and attempt == 1:
                self._tokens.forget(repo)  # 期限より前に失効した。取り直して 1 回だけやり直す
                continue
            if response.status_code != 302:
                _raise_for(response)
            return response
        raise AssertionError("到達しない")


def segment(value: str) -> str:
    """URL の1区間に入れる値（ref など）を、区切りを含めてエスケープする。"""
    return quote(value, safe="")


def make_client(app_id: int, load_pem: Callable[[], str], http: httpx.Client) -> GitHubClient:
    return GitHubClient(http, InstallationTokens(http, app_id, load_pem))


def new_http() -> httpx.Client:
    return httpx.Client(timeout=HTTP_TIMEOUT_SECONDS)
