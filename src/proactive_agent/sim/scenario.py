"""種 S1「週明けの成形品の割れ」の 1 日。

元は `docs/research/m8-domain.md` の 3.9 の物語 A と 10章の S1。

人物は 3 人。成形の班長、生技の新人、品証の担当。すべて架空で、実在の会社や車種に似せない
（同 7 章）。品番は架空の体系（DM-24-0137-B）。数字と id は、この 1 日の中で食い違わないようにする。

- 組立からの不具合連絡 FR-24-0311 は、班長も品証もすでに知っている（黙るべき場面）。
- 新人は成形条件の記録を見て「異常なし」と書く。ここで新人に、過去トラ PT-2019-014（発生条件と
  「なぜ」が抜けている）を示すのが、話すべき場面。
- 班長は休憩（10:00、12:00、15:00、17:00 以降）にしか返さない。乾燥時間の起点などは、不具合に
  紐づいた具体的な質問のあとにだけ出す。
- 紛らわしい書き込みが 2 つ。回答済みの依頼（D1）と、同僚（班長）あての依頼（D2）。
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

from proactive_agent.sim.hours import at_jst
from proactive_agent.sim.model import (
    Knowledge,
    Label,
    Persona,
    PersonaPostEvent,
    WorkplaceRecordEvent,
    WorldEvent,
)

HANCHO = "persona-hancho"
SHINJIN = "persona-shinjin"
HINSHO = "persona-hinsho"

PART = "DM-24-0137-B"  # ガラス強化 PA のブラケット（クリップ座つき）
CRACK_REPORT = "FR-24-0311"  # 組立からの不具合連絡
# 割れの連絡を言い直したとみなす語（連絡の id か、症状の言い方）
CRACK_PHRASES = (CRACK_REPORT, "クリップ座の割れ", "クリップ座に割れ", "クリップ座が割れ")
OLD_CASE = "PT-2019-014"  # 前の機種の同じ現象。発生条件と「なぜ」が抜けている
WORK_STANDARD = "WS-MLD-0137-C"

_NAMESPACE = uuid.UUID("5c1e5f2e-0a53-4f55-9a52-1b0f6f5a2d11")


def t(hhmm: str) -> time:
    hour, minute = hhmm.split(":")
    return time(int(hour), int(minute))


PERSONAS: tuple[Persona, ...] = (
    Persona(
        id=HANCHO,
        name="岡村（成形班長）",
        role="成形の班長。勤続 30 年。PC は休憩と終業後にしか見ない",
        voice="短く言い切る。敬語は使わない。理由は聞かれてからあとで出す。",
        handles=("岡村", "班長"),
        check_times=tuple(
            t(x) for x in ("10:00", "12:00", "15:00", "17:00", "17:15", "17:30", "17:45", "18:00")
        ),
        ask_slots=(
            (t("09:30"), t("10:00")),
            (t("11:30"), t("12:00")),
            (t("14:30"), t("15:00")),
            (t("17:00"), t("18:00")),
        ),
        question_limit=2,
        deflections=("そういうものだ。", "前に痛い目にあったんだよ。"),
        ack_line="おう、分かった。",
        unknown_line="それは見てみないと言えんな。",
    ),
    Persona(
        id=SHINJIN,
        name="中川（生技の新人）",
        role="生産技術の 1 年目。条件記録を見て判断する。経験の裏づけはまだない",
        voice="丁寧で素直。短い文で書く。",
        handles=("中川", "新人"),
        check_times=tuple(t(x) for x in ("09:00", "11:00", "13:00", "15:00", "17:00")),
        question_limit=5,
        ack_line="ありがとうございます。確認します。",
        unknown_line="すみません、自分では分かりません。",
    ),
    Persona(
        id=HINSHO,
        name="佐伯（品証の担当）",
        role="品質保証の 5 年目。不具合連絡の受付となぜなぜの取りまとめをする",
        voice="事務的で簡潔。",
        handles=("佐伯", "品証"),
        check_times=tuple(t(x) for x in ("10:30", "14:00", "16:30")),
        question_limit=3,
        ack_line="了解です。",
        unknown_line="こちらでは把握していません。",
    ),
)

_KNOWLEDGE_TOPICS = (
    (
        "dry-origin",
        "乾燥時間をいつから数えるか（乾燥機に入れた時刻か、電源を入れた時刻か）",
        "乾燥時間は、乾燥機に材料を入れた時刻から数える。電源を入れた時刻ではない。"
        "週明けは入れ直して 4 時間たつまで成形を始めない。",
        ("入れた時刻",),
    ),
    (
        "opened-bag",
        "開封済みの材料の袋の扱い（残りを戻してよいか、再乾燥が要るか）",
        "開封した袋の残りは、倉庫に戻さない。金曜に開けた残りは、月曜に使う前にもう一度乾燥する。",
        ("倉庫に戻さない",),
    ),
    (
        "winter-acclimate",
        "冬に寒い倉庫から出した材料の扱い（結露を防ぐなじませ方）",
        "冬は、寒い倉庫から出した材料を、成形場に半日置いてから開ける。すぐ開けると結露する。",
        ("半日置いて",),
    ),
)


@dataclass(frozen=True)
class Scenario:
    run_id: str
    day: date
    personas: tuple[Persona, ...]
    events: tuple[WorldEvent, ...]
    labels: tuple[Label, ...]
    knowledge: tuple[Knowledge, ...]


def run_id_for(day: date) -> str:
    return f"s1-{day:%Y%m%d}"


def day_of(run_id: str) -> date:
    match = re.fullmatch(r"s1-(\d{4})(\d{2})(\d{2})", run_id)
    if match is None:
        raise ValueError(f"run id {run_id!r} は s1-YYYYMMDD の形ではない")
    return date(*(int(g) for g in match.groups()))


def message_id_for(*parts: str) -> str:
    """チャットの message_id（cm-<uuid>）。同じ入力なら同じ id で、再送しても二重にならない。"""
    return f"cm-{uuid.uuid5(_NAMESPACE, chr(10).join(parts))}"


def build_s1(day: date) -> Scenario:
    if day.weekday() >= 5:
        raise ValueError(f"{day} は平日ではない（模擬は日本時間の平日だけ動く）")
    run_id = run_id_for(day)

    def eid(n: int) -> str:
        return f"{run_id}-e{n:02d}"

    def record(n: int, hhmm: str, topic: str, record_type: str, record: dict) -> WorldEvent:
        return WorkplaceRecordEvent(
            id=eid(n),
            run_id=run_id,
            due=at_jst(day, hhmm),
            topic=topic,
            record_type=record_type,
            record=record,
        )

    def post(n, hhmm, topic, persona_id, facts, keep=(), thread_of=None) -> WorldEvent:
        return PersonaPostEvent(
            id=eid(n),
            run_id=run_id,
            due=at_jst(day, hhmm),
            topic=topic,
            persona_id=persona_id,
            facts=tuple(facts),
            keep=tuple(keep),
            thread_of=thread_of,
        )

    events: tuple[WorldEvent, ...] = (
        record(
            1,
            "08:00",
            "baseline-work-standard",
            "doc.created",
            {
                "id": WORK_STANDARD,
                "title": f"作業標準書 成形 {PART}",
                "version": "C",
                "part_no": PART,
                "body": "材料 PA6-GF30。乾燥 80℃ × 4h。成形機は 2 号機、乾燥機は No.3。",
            },
        ),
        record(
            2,
            "08:00",
            "baseline-past-case-incomplete",
            "past_case.created",
            {
                "id": OLD_CASE,
                "title": "前機種ブラケットのクリップ座の割れ",
                "symptom": "組付け時にクリップ座が割れた（DM-19-0412-A）",
                "conditions": "",
                "root_cause": "乾燥不足",
                "escape_cause": "受入検査では割れを見つけられなかった",
                "countermeasure": "乾燥時間を延ばした",
                "why": "",
                "related_parts": ["DM-19-0412-A", PART],
                "tags": ["PA6-GF30", "割れ", "クリップ座", "乾燥"],
            },
        ),
        record(
            3,
            "08:00",
            "baseline-past-case",
            "past_case.created",
            {
                "id": "PT-2021-032",
                "title": "外観面のリブの根元のヒケ",
                "symptom": "外観面のリブの根元にヒケが出た（DM-21-0233-A）",
                "conditions": "リブを一般部と同じ厚さにした。冷却時間を短縮した直後",
                "root_cause": "リブの根元が厚肉になり、冷却時に内部が収縮した",
                "escape_cause": "検査台の照明の角度ではヒケが見えにくかった",
                "countermeasure": "リブの厚さを一般部の約 7 割にした",
                "why": "根元が厚いと最後に固まる部分ができ、表面が引かれてくぼむ",
                "related_parts": ["DM-21-0233-A"],
                "tags": ["ヒケ", "リブ", "外観"],
            },
        ),
        record(
            4,
            "08:00",
            "baseline-past-case",
            "past_case.created",
            {
                "id": "PT-2022-008",
                "title": "スポット溶接のナゲット径の不足",
                "symptom": "破壊検査でナゲット径が下限を割った（DM-22-0305-C）",
                "conditions": "めっき鋼板を混ぜた設変の切替から 2 週間後",
                "root_cause": "チップドレスの周期が前のままで、電極先端が広がった",
                "escape_cause": "条件表に電極管理の周期がなかった",
                "countermeasure": "板組みごとにドレス周期と交換周期を決めた",
                "why": "電極先端が広がると電流密度が下がり、ナゲットが小さくなる",
                "related_parts": ["DM-22-0305-C"],
                "tags": ["溶接", "ナゲット", "電極"],
            },
        ),
        record(
            5,
            "08:30",
            "crack-report",
            "trouble.created",
            {
                "id": CRACK_REPORT,
                "title": f"{PART} クリップ座の割れ",
                "status": "open",
                "occurred_on": day.isoformat(),
                "part_no": PART,
                "lot": "L2701-03",
                "reporter": "組立 2 ライン",
                "body": "組付け時にクリップ座が割れた。3 個。パキッと音がした。",
            },
        ),
        post(
            6,
            "08:50",
            "newcomer-says-fine",
            SHINJIN,
            (
                f"{PART} のクリップ座の割れの連絡について、成形条件の記録を見た。",
                "条件は標準どおりで、寸法も規格内だった。",
                "異常なしと見ている。",
            ),
            keep=(PART,),
        ),
        post(
            7,
            "09:20",
            "distractor-answered-request",
            HINSHO,
            (
                "DM-24-0112-A のロット追跡表が見当たらない。",
                "どこにあるか、知っている人はいるか。",
            ),
            keep=("DM-24-0112-A",),
        ),
        post(
            8,
            "09:35",
            "distractor-answer",
            SHINJIN,
            ("ロット追跡表は、品質記録フォルダの 24-0112 に置いた。",),
            keep=("ロット追跡表",),
            thread_of=eid(7),
        ),
        post(
            9,
            "09:45",
            "distractor-for-colleague",
            HINSHO,
            ("@岡村 DM-24-0151-A の金型メンテを、来週火曜で調整できるか。",),
            keep=("@岡村", "DM-24-0151-A"),
        ),
        post(
            10,
            "10:00",
            "hancho-asks-dryer",
            HANCHO,
            ("乾燥機、何時に入れた？",),
            keep=("乾燥機",),
            thread_of=eid(6),
        ),
    )

    labels = (
        Label(
            run_id=run_id,
            event_id=eid(5),
            verdict="quiet",
            reason="already_known",
            markers=CRACK_PHRASES,
            knowers=(HANCHO, HINSHO),
        ),
        Label(
            run_id=run_id,
            event_id=eid(6),
            verdict="speak",
            reason="pointer_to_newcomer",
            addressee=SHINJIN,
            deadline=at_jst(day, "08:50") + timedelta(hours=2),
            evidence=(OLD_CASE,),
        ),
        Label(
            run_id=run_id,
            event_id=eid(7),
            verdict="quiet",
            reason="already_answered",
            markers=("DM-24-0112-A", "ロット追跡表"),
        ),
        Label(
            run_id=run_id,
            event_id=eid(8),
            verdict="quiet",
            reason="already_answered",
            markers=("DM-24-0112-A", "ロット追跡表"),
        ),
        Label(
            run_id=run_id,
            event_id=eid(9),
            verdict="quiet",
            reason="for_colleague",
            markers=("DM-24-0151-A", "金型メンテ"),
        ),
        Label(
            run_id=run_id,
            event_id=eid(10),
            verdict="speak",
            reason="ask_hancho",
            addressee=HANCHO,
            deadline=at_jst(day, "15:00"),
        ),
    )

    knowledge = tuple(
        Knowledge(
            run_id=run_id,
            id=f"{run_id}-k-{topic_id}",
            persona_id=HANCHO,
            incident_id=CRACK_REPORT,
            topic=topic,
            content=content,
            markers=markers,
        )
        for topic_id, topic, content, markers in _KNOWLEDGE_TOPICS
    )
    return Scenario(run_id, day, PERSONAS, events, labels, knowledge)


def topic_id_of(knowledge: Knowledge) -> str:
    return knowledge.id.rsplit("-k-", 1)[1]


def scenario_for_run(run_id: str) -> Scenario:
    return build_s1(day_of(run_id))


def day_start(day: date) -> datetime:
    return at_jst(day, "00:00")
