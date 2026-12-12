"""ローカルの script とコンソールが、サインインしている自分（az login）の Entra オブジェクト ID を
実行時に引く。コードにも設定にも、人の ID は書かない（設計書 18章）。

トークンの署名は検証しない。自分の az login が出したトークンを、自分で読むだけだから。
承認の関所（gate.py）は、actor_id が本物かを確かめない。送る側が保証する（4.7 の信頼の境界）。
"""

from __future__ import annotations

import base64
import json

from azure.core.credentials import TokenCredential
from azure.identity import AzureCliCredential

ARM_SCOPE = "https://management.azure.com/.default"


def oid_of_token(token: str) -> str:
    payload = token.split(".")[1]
    claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    oid = claims.get("oid")
    if not isinstance(oid, str) or not oid:
        raise RuntimeError("トークンに oid がない（ユーザーとしてサインインしていない）")
    return oid


def signed_in_oid(credential: TokenCredential | None = None) -> str:
    """az login の本人の oid。呼ぶたびにトークンを引くので、サインインし直せば変わる。"""
    return oid_of_token((credential or AzureCliCredential()).get_token(ARM_SCOPE).token)
