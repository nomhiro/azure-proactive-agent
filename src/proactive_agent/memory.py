"""プロジェクトごとの memory（設計書 4.5）。

`MemoryScope` がパスを Blob の名前に変える唯一の場所で、範囲の外へ出るパスをここで拒否する。
モデルが決めた文字列は、必ずこの層を通ってから Blob に届く。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Protocol

from azure.core.exceptions import ResourceNotFoundError
from azure.storage.blob import ContainerClient, ContentSettings

# エージェントが書き換えてはいけないファイル（メンバー表と承認者を持つ）。
READ_ONLY_PATHS = frozenset({"charter.md"})
MAX_PATH_LENGTH = 256
MAX_CONTENT_BYTES = 64 * 1024

_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_DRIVE_SEGMENT = re.compile(r"^[A-Za-z]:$")


class MemoryAccessError(Exception):
    """範囲外のパスや、書き込めないファイルへのアクセス。モデルに理由を返してよい。"""


@dataclass(frozen=True)
class MemoryScope:
    tenant_id: str
    project_id: str

    def __post_init__(self) -> None:
        for name, value in (("tenant_id", self.tenant_id), ("project_id", self.project_id)):
            if not _ID_PATTERN.fullmatch(value):
                raise MemoryAccessError(f"{name} に使えない文字がある: {value!r}")

    @property
    def prefix(self) -> str:
        return f"{self.tenant_id}/{self.project_id}/"

    def blob_name(self, path: str) -> str:
        return self.prefix + _checked_path(path)

    def blob_prefix(self, directory: str) -> str:
        """memory_list 用。空なら範囲全体、そうでなければ directory 配下。"""
        directory = directory.strip().removesuffix("/")
        if not directory:
            return self.prefix
        return self.prefix + _checked_path(directory) + "/"


def _checked_path(path: str) -> str:
    if not path or len(path) > MAX_PATH_LENGTH:
        raise MemoryAccessError("パスが空か長すぎる")
    if "\\" in path:
        raise MemoryAccessError("バックスラッシュは使えない")
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in path):
        raise MemoryAccessError("制御文字は使えない")
    if path.startswith("/"):
        raise MemoryAccessError("絶対パスは使えない")
    for segment in path.split("/"):
        if segment in ("", ".", ".."):
            raise MemoryAccessError("空の区切り、. と .. は使えない")
        if _DRIVE_SEGMENT.fullmatch(segment):
            raise MemoryAccessError("ドライブ指定は使えない")
    return path


class MemoryStore(Protocol):
    """Blob 名で読み書きする入れ物。範囲の検査はしない（MemoryScope の仕事）。"""

    def get(self, name: str) -> str | None: ...

    def put(self, name: str, content: str) -> None: ...

    def names(self, prefix: str) -> list[str]: ...


class Memory:
    """1つのプロジェクトの memory。ツールとプロンプトの組み立てはこれだけを使う。"""

    def __init__(self, scope: MemoryScope, store: MemoryStore) -> None:
        self.scope = scope
        self._store = store

    def read(self, path: str) -> str | None:
        return self._store.get(self.scope.blob_name(path))

    def write(self, path: str, content: str) -> None:
        blob_name = self.scope.blob_name(path)
        if path.casefold() in READ_ONLY_PATHS:
            raise MemoryAccessError(f"{path} は読み取り専用で、書き込めない")
        if len(content.encode()) > MAX_CONTENT_BYTES:
            raise MemoryAccessError(f"内容が大きすぎる（上限 {MAX_CONTENT_BYTES} バイト）")
        self._store.put(blob_name, content)

    def list(self, directory: str = "") -> list[str]:
        prefix = self.scope.blob_prefix(directory)
        return sorted(name.removeprefix(self.scope.prefix) for name in self._store.names(prefix))


class BlobStore:
    """Blob Storage の memory コンテナー。認証は呼び出し側が渡す credential（Entra ID）。"""

    def __init__(self, container: ContainerClient) -> None:
        self._container = container

    def get(self, name: str) -> str | None:
        try:
            return self._container.download_blob(name).readall().decode()
        except ResourceNotFoundError:
            return None

    def put(self, name: str, content: str) -> None:
        self._container.upload_blob(
            name,
            content.encode(),
            overwrite=True,
            content_settings=ContentSettings(content_type="text/markdown; charset=utf-8"),
        )

    def names(self, prefix: str) -> list[str]:
        return [blob.name for blob in self._container.list_blobs(name_starts_with=prefix)]
