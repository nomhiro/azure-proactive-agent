"""模擬の Cosmos DB の store、起こす予約の Service Bus、時間帯、設定、job の入口。"""

import json
from datetime import datetime, time

import pytest
from azure.cosmos.exceptions import CosmosResourceNotFoundError

from fakes_sim import DAY, FakeWakes, FakeWriter, RuleJudge, SimHarness
from proactive_agent.sim import job
from proactive_agent.sim.cosmos import CosmosHidden, CosmosLog, CosmosWorld
from proactive_agent.sim.hours import JST, SimHours, at_jst
from proactive_agent.sim.memory import InMemoryHidden, InMemoryLog, InMemoryWorld
from proactive_agent.sim.model import EmitLog, PersonaState, ReplyLog, SeenLog, VerdictLog
from proactive_agent.sim.ports import WakeLease
from proactive_agent.sim.scenario import build_s1
from proactive_agent.sim.settings import SimSettings
from proactive_agent.sim.wakes import ServiceBusWakeQueue

SCENARIO = build_s1(DAY)
RUN = SCENARIO.run_id


class FakeContainer:
    """upsert、read、パーティション内の query（run_id と doc の絞り込みだけ）。"""

    def __init__(self) -> None:
        self.items: dict[tuple[str, str], dict] = {}

    def upsert_item(self, body):
        self.items[(body["run_id"], body["id"])] = {**body, "_etag": "x", "_ts": 1}

    def read_item(self, item, partition_key):
        try:
            return self.items[(partition_key, item)]
        except KeyError:
            raise CosmosResourceNotFoundError(message="not found") from None

    def query_items(self, query, parameters, partition_key):
        params = {p["name"]: p["value"] for p in parameters}
        return [
            v
            for (run, _), v in sorted(self.items.items())
            if run == params["@run"] == partition_key and v["doc"] == params["@doc"]
        ]


def stores(kind):
    if kind == "memory":
        return InMemoryWorld(), InMemoryHidden(), InMemoryLog()
    return (
        CosmosWorld(FakeContainer()),
        CosmosHidden(FakeContainer()),
        CosmosLog(FakeContainer()),
    )


@pytest.mark.parametrize("kind", ["memory", "cosmos"])
def test_the_stores_round_trip_every_model(kind):
    world, hidden, log = stores(kind)
    world.put_events(SCENARIO.events)
    world.put_events(SCENARIO.events)  # 冪等
    assert world.events(RUN) == sorted(SCENARIO.events, key=lambda e: (e.due, e.id))
    state = PersonaState(
        run_id=RUN,
        persona_id="persona-hancho",
        last_check=at_jst(DAY, "10:00"),
        handled=("m1",),
        acked_threads=("t",),
        released=("k",),
    )
    assert world.get_state(RUN, "persona-hancho") == PersonaState(
        run_id=RUN, persona_id="persona-hancho"
    )
    world.put_state(state)
    assert world.get_state(RUN, "persona-hancho") == state

    hidden.put_labels(SCENARIO.labels)
    hidden.put_knowledge(SCENARIO.knowledge)
    assert sorted(hidden.labels(RUN), key=lambda x: x.event_id) == sorted(
        SCENARIO.labels, key=lambda x: x.event_id
    )
    assert {k.id for k in hidden.knowledge(RUN, "persona-hancho")} == {
        k.id for k in SCENARIO.knowledge
    }
    assert hidden.knowledge(RUN, "persona-shinjin") == []
    assert hidden.labels("other") == []

    now = at_jst(DAY, "10:00")
    entries = [
        EmitLog(
            run_id=RUN,
            at=now,
            event_id="e",
            channel="chat",
            persona_id="p",
            message_id="m",
            text="t",
        ),
        SeenLog(
            run_id=RUN,
            at=now,
            message_id="m",
            thread_id="t",
            posted_at=now,
            text="x",
            addressees=("p",),
        ),
        VerdictLog(
            run_id=RUN,
            at=now,
            persona_id="p",
            message_id="m",
            verdict="concrete",
            incident_tied=True,
            topic_ids=("a",),
            reason="r",
            source="judge",
            nth=1,
        ),
        ReplyLog(
            run_id=RUN,
            at=now,
            persona_id="p",
            in_reply_to="m",
            reply_kind="release",
            message_id="r",
            thread_id="t",
            text="y",
            released=("k",),
        ),
    ]
    for entry in entries:
        log.put(entry)
        log.put(entry)  # 同じ id は上書き
    assert sorted(log.entries(RUN), key=lambda e: e.id) == sorted(entries, key=lambda e: e.id)


def test_the_cosmos_documents_carry_a_type_tag_and_the_partition_key_and_drop_cosmos_fields():
    container = FakeContainer()
    log = CosmosLog(container)
    log.put(EmitLog(run_id=RUN, at=at_jst(DAY, "08:00"), event_id="e1", channel="workplace"))
    (stored,) = container.items.values()
    assert stored["run_id"] == RUN and stored["doc"] == "log" and stored["id"] == "emit:e1"
    assert log.entries(RUN)[0].event_id == "e1"  # _etag と doc は読むときに落ちる


# ---- 時間帯 ----


def test_working_hours_are_japan_weekdays_and_clamp_moves_forward():
    hours = SimHours()
    assert hours.contains(at_jst(DAY, "08:00")) and hours.contains(at_jst(DAY, "18:00"))
    assert not hours.contains(at_jst(DAY, "07:59")) and not hours.contains(at_jst(DAY, "18:01"))
    saturday = datetime(2027, 1, 23, 10, 0, tzinfo=JST)
    assert not hours.contains(saturday)
    assert hours.clamp(saturday) == datetime(2027, 1, 25, 8, 0, tzinfo=JST)
    assert hours.clamp(datetime(2027, 1, 22, 19, 0, tzinfo=JST)) == datetime(
        2027, 1, 25, 8, 0, tzinfo=JST
    )
    assert hours.clamp(at_jst(DAY, "07:00")) == at_jst(DAY, "08:00")
    assert hours.clamp(at_jst(DAY, "12:00")) == at_jst(DAY, "12:00")
    assert SimHours(end=time(17, 0)).day_end(DAY) == at_jst(DAY, "17:00")


# ---- Service Bus ----


class FakeSender:
    def __init__(self, sent, message_ids):
        self.sent, self.message_ids = sent, message_ids

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def schedule_messages(self, message, at):
        self.sent.append((b"".join(message.body).decode(), at))
        self.message_ids.append(message.message_id)


class FakeReceiver:
    def __init__(self, messages, completed):
        self.messages, self.completed, self.closed = messages, completed, False

    def receive_messages(self, max_message_count):
        return self.messages[:max_message_count]

    def complete_message(self, message):
        self.completed.append(message)

    def close(self):
        self.closed = True


class FakeBus:
    def __init__(self, incoming=()):
        self.sent, self.completed, self.incoming = [], [], list(incoming)
        self.message_ids = []
        self.queues = []

    def get_queue_sender(self, queue):
        self.queues.append(queue)
        return FakeSender(self.sent, self.message_ids)

    def get_queue_receiver(self, queue, max_wait_time, auto_lock_renewer):
        self.queues.append(queue)
        self.renewer = auto_lock_renewer
        return FakeReceiver(self.incoming, self.completed)


def test_the_wake_queue_schedules_a_message_with_the_run_id_for_the_time():
    bus = FakeBus()
    ServiceBusWakeQueue(bus).schedule(RUN, at_jst(DAY, "10:00"))
    assert bus.queues == ["sim"]
    assert json.loads(bus.sent[0][0]) == {"run_id": RUN} and bus.sent[0][1] == at_jst(DAY, "10:00")
    assert bus.message_ids == [f"sim-wake-{RUN}-20270118T010000Z"]


def test_the_wake_queue_completes_the_message_only_when_asked():
    from types import SimpleNamespace

    message = SimpleNamespace(body=[json.dumps({"run_id": RUN}).encode()])
    bus = FakeBus([message])
    lease = ServiceBusWakeQueue(bus).receive()
    assert lease.run_id == RUN and bus.completed == []
    lease.complete()
    assert bus.completed == [message]
    assert ServiceBusWakeQueue(FakeBus()).receive() is None


# ---- 設定と job ----

ENV = {
    "SIM_COSMOS_ENDPOINT": "https://sim.documents.azure.com",
    "SIM_COSMOS_DATABASE": "sim",
    "AZURE_SERVICEBUS_ENDPOINT": "https://bus.servicebus.windows.net:443/",
    "SIM_INGEST_URL": "https://ingest.test",
    "SIM_INGEST_AUDIENCE": "api://ingest",
    "SIM_CHAT_URL": "https://chat.test",
    "SIM_CHAT_AUDIENCE": "api://chat",
    "SIM_PERSONA_DEPLOYMENT": "persona-dep",
    "AZURE_FOUNDRY_ACCOUNT_NAME": "acct",
}


def test_settings_come_from_the_environment_with_defaults():
    s = SimSettings.from_env(ENV)
    assert s.servicebus_fqdn == "bus.servicebus.windows.net"
    assert (s.wake_queue, s.project_id, s.workplace_id) == ("sim", "k2-door", "k2-door")
    assert s.judge_deployment == "persona-dep"
    assert s.openai_endpoint == "https://acct.openai.azure.com"
    assert s.hours.end == time(18, 0)
    custom = SimSettings.from_env(
        {
            **ENV,
            "SIM_JUDGE_DEPLOYMENT": "judge-dep",
            "SIM_OPENAI_ENDPOINT": "https://x",
            "SIM_DAY_END": "17:30",
        }
    )
    assert (custom.judge_deployment, custom.openai_endpoint, custom.hours.end) == (
        "judge-dep",
        "https://x",
        time(17, 30),
    )
    with pytest.raises(RuntimeError, match="SIM_INGEST_URL"):
        SimSettings.from_env({k: v for k, v in ENV.items() if k != "SIM_INGEST_URL"})


class LeasingWakes(FakeWakes):
    def __init__(self, lease: WakeLease | None) -> None:
        super().__init__()
        self.lease = lease

    def receive(self):
        return self.lease


def wiring_of(h: SimHarness, wakes) -> job.Wiring:
    return job.Wiring(h.world, h.hidden, h.log, h.ingest, h.sim_chat, h.writer, h.judge, wakes)


def test_the_job_seeds_a_day_then_runs_the_message_it_received_and_completes_it():
    fresh = SimHarness()
    fresh.world, fresh.hidden = InMemoryWorld(), InMemoryHidden()
    done = []
    wakes = LeasingWakes(WakeLease(RUN, lambda: done.append(1)))
    wiring = job.Wiring(
        fresh.world,
        fresh.hidden,
        fresh.log,
        fresh.ingest,
        fresh.sim_chat,
        FakeWriter(),
        RuleJudge(),
        wakes,
    )
    assert job.main(["seed", "--date", DAY.isoformat()], env=ENV, wire=lambda s: wiring) == 0
    assert wakes.scheduled == [(RUN, at_jst(DAY, "08:00"))]
    assert len(fresh.world.events(RUN)) == len(SCENARIO.events)

    def clock():
        return at_jst(DAY, "08:30")

    assert job.main(["run-due"], env=ENV, clock=clock, wire=lambda s: wiring) == 0
    assert done == [1]
    assert len(fresh.ingested.sent) == 5
    assert wakes.scheduled[-1] == (RUN, at_jst(DAY, "08:50"))


def test_the_job_does_nothing_without_a_message_and_does_not_complete_on_failure():
    fresh = SimHarness()
    nothing = LeasingWakes(None)
    out = job.run_due(
        None, SimSettings.from_env(ENV), wiring_of(fresh, nothing), lambda: at_jst(DAY, "09:00")
    )
    assert "何もしない" in out and not fresh.ingested.sent

    done = []
    wakes = LeasingWakes(WakeLease(RUN, lambda: done.append(1)))
    wiring = wiring_of(fresh, wakes)
    fresh.sim_chat.channel = lambda *a: (_ for _ in ()).throw(RuntimeError("チャットに届かない"))
    with pytest.raises(RuntimeError):
        job.run_due(None, SimSettings.from_env(ENV), wiring, lambda: at_jst(DAY, "09:00"))
    assert done == []  # 完了にしないので、メッセージは再配信される


def test_a_run_id_that_is_not_a_scenario_day_is_refused():
    fresh = SimHarness()
    with pytest.raises(ValueError):
        job.run_due(
            "nonsense", SimSettings.from_env(ENV), wiring_of(fresh, FakeWakes()), lambda: DAY
        )
