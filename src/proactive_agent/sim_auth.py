"""模擬の職場の job が入れる所（ingest の `/workplace`、チャットアプリの `/sim/...`）の入口の検査。

Container Apps の組み込みの認証（Easy Auth）が bearer トークンを検証し、通った要求にだけ
`X-MS-CLIENT-PRINCIPAL-ID`（呼び出した主体のオブジェクト ID）を付ける。外からの要求はこの見出しを
付けられない（設計書 21.16 の 1）。テナントのどのクライアントでもトークンは取れるので、アプリは
この ID を、設定に置いた模擬の job の ID と比べる。

設定がない、または UUID の形でないときは、どの要求も受けない（fail closed）。
"""

from __future__ import annotations

import hmac
import logging
import os
import uuid
from collections.abc import Mapping
from typing import Literal

log = logging.getLogger(__name__)

SIM_WRITER_ENV = "SIM_WRITER_PRINCIPAL_ID"
PRINCIPAL_ID_HEADER = "x-ms-client-principal-id"

SimCheck = Literal["ok", "unauthenticated", "forbidden"]
# 見出しがない（Easy Auth を通っていない）は 401、通ったが別の主体、または設定がないは 403
DENIAL_STATUS: dict[SimCheck, int] = {"ok": 200, "unauthenticated": 401, "forbidden": 403}


def sim_writer_principal_id(env: Mapping[str, str] = os.environ) -> str | None:
    """設定した模擬の job のオブジェクト ID（小文字の UUID）。未設定や読めない値は None。"""
    raw = env.get(SIM_WRITER_ENV, "").strip()
    if not raw:
        return None
    try:
        return str(uuid.UUID(raw))
    except ValueError:
        log.warning(
            "%s が UUID の形でない。模擬の job の経路は、どの要求も受けない", SIM_WRITER_ENV
        )
        return None


def check_sim_writer(headers: Mapping[str, str], expected: str | None) -> SimCheck:
    """見出し（キーは小文字。Starlette の Headers でもよい）が、模擬の job の ID と一致するか。"""
    if expected is None:
        return "forbidden"
    raw = headers.get(PRINCIPAL_ID_HEADER)
    if not raw:
        return "unauthenticated"
    try:
        presented = str(uuid.UUID(raw.strip()))
    except ValueError:
        return "forbidden"
    return "ok" if hmac.compare_digest(presented.encode(), expected.encode()) else "forbidden"
