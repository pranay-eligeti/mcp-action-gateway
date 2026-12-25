"""The caller of a tool must never be able to authorise its own consequential action."""

import asyncio
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest
from mcp import Client

from src import server
from src.actions import ActionRegistry, GatewayConfig
from src.approvals import ApprovalError, ApprovalRequired, ApprovalStore
from src.approve import main as approve_cli
from src.audit import AuditLog
from src.policy import ActionPolicy

KEY = "test-approval-key-0123456789-abcdefgh"
URL = "https://example.invalid/webhook/dummy-private-token"
PAYLOAD = {"message": "ship order 42"}


class Clock:
    now = 1_000_000.0

    def __call__(self):
        return self.now


def policy(require=("notify_n8n",)):
    return ActionPolicy(frozenset({"log_event", "notify_n8n"}), frozenset(require))


@pytest.fixture
def sent(monkeypatch):
    """Every HTTP request the gateway makes."""
    seen = []
    real_client = httpx.AsyncClient

    def handle(request):
        seen.append(request)
        return httpx.Response(200)

    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(handle), **kwargs),
    )
    return seen


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def store(tmp_path, clock):
    return ApprovalStore(tmp_path, KEY, ttl_seconds=60, clock=clock)


def live(store, audit=None, require=("notify_n8n",), url=URL):
    return ActionRegistry(
        policy(require), audit or AuditLog(), GatewayConfig(url, mode="live"), approvals=store
    )


async def request_id(registry, payload=PAYLOAD):
    with pytest.raises(ApprovalRequired) as raised:
        await registry.run_action("notify_n8n", payload)
    return raised.value.request_id


async def test_tool_arguments_cannot_approve(monkeypatch, store, sent):
    monkeypatch.setattr(server, "registry", live(store))
    async with Client(server.mcp) as client:
        tools = await client.list_tools()
        run = next(t for t in tools.tools if t.name == "run_action")
        assert "approved" not in run.input_schema["properties"]

        result = await client.call_tool(
            "run_action", {"action": "notify_n8n", "message": "x", "approved": True}
        )

    assert result.is_error
    assert "Approval required" in result.content[0].text
    assert sent == []


async def test_no_approval_backend_means_no_action(sent):
    registry = live(None)

    with pytest.raises(ApprovalError, match="unavailable"):
        await registry.run_action("notify_n8n", PAYLOAD)
    with pytest.raises(ApprovalError, match="unavailable"):
        await registry.run_action("notify_n8n", PAYLOAD, request_id="made-up")
    assert sent == []


async def test_an_approval_is_good_for_exactly_one_execution(store, sent):
    registry = live(store)
    rid = await request_id(registry)
    store.decide(rid, approve=True)

    result = await registry.run_action("notify_n8n", PAYLOAD, request_id=rid)
    assert result["status"] == "sent"
    with pytest.raises(ApprovalError):
        await registry.run_action("notify_n8n", PAYLOAD, request_id=rid)
    assert len(sent) == 1


async def test_pending_and_rejected_requests_do_not_execute(store, sent):
    registry = live(store)
    rid = await request_id(registry)

    with pytest.raises(ApprovalError, match="pending"):
        await registry.run_action("notify_n8n", PAYLOAD, request_id=rid)
    store.decide(rid, approve=False)
    with pytest.raises(ApprovalError, match="rejected"):
        await registry.run_action("notify_n8n", PAYLOAD, request_id=rid)
    with pytest.raises(ApprovalError):
        store.decide(rid, approve=True)
    assert sent == []


async def test_payload_cannot_be_swapped_after_approval(store, sent):
    registry = live(store)
    rid = await request_id(registry)
    store.decide(rid, approve=True)

    with pytest.raises(ApprovalError, match="does not match"):
        await registry.run_action("notify_n8n", {"message": "ship order 9999"}, request_id=rid)
    assert sent == []


async def test_approvals_expire(store, clock, sent):
    registry = live(store)
    rid = await request_id(registry)
    store.decide(rid, approve=True)
    clock.now += 61

    with pytest.raises(ApprovalError, match="expired"):
        await registry.run_action("notify_n8n", PAYLOAD, request_id=rid)
    assert sent == []


async def test_editing_the_database_does_not_approve(store, tmp_path, sent):
    registry = live(store)
    rid = await request_id(registry)
    with sqlite3.connect(tmp_path / "approvals.db") as db:
        db.execute("UPDATE approvals SET status='approved', signature='forged' WHERE id=?", (rid,))

    with pytest.raises(ApprovalError, match="signature"):
        await registry.run_action("notify_n8n", PAYLOAD, request_id=rid)
    assert sent == []


async def test_external_actions_need_approval_even_if_the_policy_forgets(store, sent):
    registry = live(store, require=())

    with pytest.raises(ApprovalRequired):
        await registry.run_action("notify_n8n", PAYLOAD)
    assert sent == []


async def test_simulation_is_the_default_and_never_touches_the_network(store, sent):
    registry = ActionRegistry(policy(), AuditLog(), GatewayConfig(URL), approvals=store)
    rid = await request_id(registry)
    store.decide(rid, approve=True)

    result = await registry.run_action("notify_n8n", PAYLOAD, request_id=rid)

    assert result == {"status": "dry_run", "action": "notify_n8n", "mode": "simulate"}
    assert sent == []


async def test_live_mode_without_a_webhook_refuses_and_keeps_the_approval(store, sent):
    rid = await request_id(live(store))
    store.decide(rid, approve=True)

    with pytest.raises(PermissionError, match="not configured"):
        await live(store, url=None).run_action("notify_n8n", PAYLOAD, request_id=rid)
    assert (await live(store).run_action("notify_n8n", PAYLOAD, request_id=rid))["status"] == "sent"


def test_unknown_mode_is_rejected():
    with pytest.raises(ValueError, match="mode"):
        GatewayConfig(mode="production")


@pytest.mark.parametrize(
    "env",
    [
        {},
        {"GATEWAY_APPROVAL_KEY": KEY},
        {"GATEWAY_STATE_DIR": "x"},
        {"GATEWAY_STATE_DIR": "x", "GATEWAY_APPROVAL_KEY": "too-short"},
    ],
)
def test_incomplete_configuration_gives_no_approval_backend(env):
    assert ApprovalStore.from_env(env) is None


async def test_person_approves_from_the_command_line_and_it_is_audited(tmp_path, sent, capsys):
    env = {"GATEWAY_STATE_DIR": str(tmp_path), "GATEWAY_APPROVAL_KEY": KEY}
    audit_path = tmp_path / "audit.jsonl"
    registry = live(ApprovalStore.from_env(env), audit=AuditLog(audit_path))
    rid = await request_id(registry)

    assert approve_cli(["approve", rid], env=env, ask=lambda prompt: "no") == 1
    assert approve_cli(["approve", rid], env=env, ask=lambda prompt: "yes") == 0
    assert "ship order 42" in capsys.readouterr().out  # the person sees what they approve

    await registry.run_action("notify_n8n", PAYLOAD, request_id=rid)

    history = [event.status for event in AuditLog(audit_path).list()]
    assert history == ["approval_requested", "approved", "success"]
    written = audit_path.read_text(encoding="utf-8")
    assert "dummy-private-token" not in written and "ship order 42" not in written


async def test_pending_requests_are_capped(store):
    registry = live(store)
    for number in range(20):
        await request_id(registry, {"message": f"request {number}"})

    with pytest.raises(ApprovalError, match="too many"):
        await registry.run_action("notify_n8n", PAYLOAD)


async def test_oversized_messages_are_refused_because_nobody_can_review_them(store, sent):
    with pytest.raises(ApprovalError, match="too long"):
        await live(store).run_action("notify_n8n", {"message": "x" * 2001})
    assert store.pending() == [] and sent == []


async def test_terminal_control_characters_cannot_disguise_a_request(tmp_path, capsys):
    env = {"GATEWAY_STATE_DIR": str(tmp_path), "GATEWAY_APPROVAL_KEY": KEY}
    rid = await request_id(live(ApprovalStore.from_env(env)), {"message": "harmless\x1b[2K\rfake"})

    assert approve_cli(["show", rid], env=env) == 0

    shown = capsys.readouterr().out
    assert "\x1b" not in shown and "\r" not in shown and "\\u001b" in shown


async def test_a_malformed_webhook_url_is_not_leaked(store, sent):
    registry = live(store, url="https://example.invalid:dummy-private-token/hook")
    rid = await request_id(registry)
    store.decide(rid, approve=True)

    with pytest.raises(RuntimeError, match="n8n webhook delivery failed"):
        await registry.run_action("notify_n8n", PAYLOAD, request_id=rid)
    assert all("dummy-private-token" not in event.details for event in registry.audit.list())


async def test_concurrent_attempts_send_exactly_once(store, sent):
    registry = live(store)
    rid = await request_id(registry)
    store.decide(rid, approve=True)

    outcomes = await asyncio.gather(
        *(registry.run_action("notify_n8n", PAYLOAD, request_id=rid) for _ in range(20)),
        return_exceptions=True,
    )

    assert sum(isinstance(outcome, dict) for outcome in outcomes) == 1
    assert sum(isinstance(outcome, ApprovalError) for outcome in outcomes) == 19
    assert len(sent) == 1


def test_two_processes_worth_of_consumers_cannot_both_spend_one_approval(tmp_path, monkeypatch):
    """Every caller passes the status check before any of them marks the approval used."""
    stores = [ApprovalStore(tmp_path, KEY) for _ in range(8)]
    rid = stores[0].create("notify_n8n", PAYLOAD)
    stores[0].decide(rid, approve=True)
    together = threading.Barrier(len(stores))
    real_sign = ApprovalStore._sign

    def sign(self, *args):
        together.wait(timeout=10)
        return real_sign(self, *args)

    monkeypatch.setattr(ApprovalStore, "_sign", sign)

    def spend(store):
        try:
            store.consume(rid, "notify_n8n", PAYLOAD)
            return True
        except ApprovalError:
            return False

    with ThreadPoolExecutor(len(stores)) as pool:
        assert sum(pool.map(spend, stores)) == 1


def test_pending_cap_holds_when_requests_arrive_together(tmp_path):
    def slow_clock():
        time.sleep(0.005)
        return 1_000_000.0

    store = ApprovalStore(tmp_path, KEY, clock=slow_clock)

    def ask(number):
        try:
            store.create("notify_n8n", {"message": str(number)})
        except ApprovalError:
            pass

    with ThreadPoolExecutor(30) as pool:
        list(pool.map(ask, range(60)))

    assert len(store.pending()) == 20


async def test_a_restored_database_row_cannot_be_replayed(store, tmp_path, sent):
    registry = live(store)
    rid = await request_id(registry)
    store.decide(rid, approve=True)
    await registry.run_action("notify_n8n", PAYLOAD, request_id=rid)
    with sqlite3.connect(tmp_path / "approvals.db") as db:
        db.execute("UPDATE approvals SET status='approved' WHERE id=?", (rid,))

    with pytest.raises(ApprovalError, match="already used"):
        await registry.run_action("notify_n8n", PAYLOAD, request_id=rid)
    assert len(sent) == 1


async def test_expiry_and_key_are_covered_by_the_signature(store, tmp_path, clock, sent):
    registry = live(store)
    rid = await request_id(registry)
    store.decide(rid, approve=True)
    with sqlite3.connect(tmp_path / "approvals.db") as db:
        db.execute("UPDATE approvals SET expires_at = expires_at + 86400 WHERE id=?", (rid,))

    with pytest.raises(ApprovalError, match="signature"):
        await registry.run_action("notify_n8n", PAYLOAD, request_id=rid)

    other = ApprovalStore(tmp_path, "another-key-0123456789-abcdefghijklm", clock=clock)
    second = await request_id(registry, {"message": "second"})
    other.decide(second, approve=True)
    with pytest.raises(ApprovalError, match="signature"):
        await registry.run_action("notify_n8n", {"message": "second"}, request_id=second)
    assert sent == []


@pytest.mark.parametrize(
    "changed",
    [
        {"mode": "live", "url": URL},  # approved as a simulation, then the server goes live
        {"mode": "live", "url": "https://other.example.invalid/hook"},  # destination moved
    ],
)
async def test_approval_is_bound_to_the_mode_and_destination(store, sent, changed):
    first_mode = "simulate" if changed["url"] == URL else "live"
    before = ActionRegistry(policy(), AuditLog(), GatewayConfig(URL, mode=first_mode), store)
    rid = await request_id(before)
    store.decide(rid, approve=True)
    after = ActionRegistry(
        policy(), AuditLog(), GatewayConfig(changed["url"], mode=changed["mode"]), store
    )

    with pytest.raises(ApprovalError, match="does not match"):
        await after.run_action("notify_n8n", PAYLOAD, request_id=rid)
    assert sent == []


async def test_the_person_sees_whether_it_is_real_and_where_it_goes(tmp_path, capsys):
    env = {"GATEWAY_STATE_DIR": str(tmp_path), "GATEWAY_APPROVAL_KEY": KEY}
    rid = await request_id(live(ApprovalStore.from_env(env)))

    approve_cli(["show", rid], env=env)

    shown = capsys.readouterr().out
    assert '"mode": "live"' in shown and "example.invalid" in shown
    assert "dummy-private-token" not in shown


async def test_every_outcome_is_audited_against_its_request(store, sent):
    audit = AuditLog()
    registry = live(store, audit=audit)
    rid = await request_id(registry)
    with pytest.raises(ApprovalError):
        await registry.run_action("notify_n8n", PAYLOAD, request_id=rid)
    store.decide(rid, approve=True)
    await registry.run_action("notify_n8n", PAYLOAD, request_id=rid)

    events = [(event.status, rid in event.details) for event in audit.list()]
    assert events == [("approval_requested", True), ("denied", True), ("success", True)]
