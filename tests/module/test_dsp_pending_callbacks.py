"""Consumer messages that arrive while a provider callback of the same process is still being delivered.

The provider commits a callback's transition only once the consumer has
acknowledged it, so a fast consumer's next message can find the callback still
pending. It waits for the callback to settle, then is answered as it would
have been after it; one still pending at the bound answers a retryable ``429``.
"""

import asyncio
import time
from collections.abc import Awaitable, Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from typing import Any

import anyio
import pytest
from starlette.testclient import TestClient
from test_dsp_config import PartyAuthenticator, as_party, config, party
from test_dsp_identity import OFFER, ONE, _message, _negotiation_request, _transfer_request
from test_dsp_state import served_handler

from httk.serve.dsp import ConsumerAuthenticator, DspProtocolError, DspProvider, DspPublicationRecord, create_dsp_app
from httk.serve.dsp.errors import _AuthorizationExpired, _RetryAfter
from httk.serve.dsp.models import NegotiationRecord, TransferRecord
from httk.serve.dsp.state import DspStateHandler, SingleProcessMemoryStateHandler
from httk.serve.http import AnonymousSessions

ALICE, BOB = party("alice"), party("bob")
BASE = "https://provider.example"
AGREEMENT = "ContractAgreementMessage"
OFFERED = "ContractOfferMessage"
START = "TransferStartMessage"
SUSPENSION = "TransferSuspensionMessage"
FINALIZATION = "ContractNegotiationEventMessage"
TERMINATION = "ContractNegotiationTerminationMessage"
TRANSFER_TERMINATION = "TransferTerminationMessage"
COMPLETION = "TransferCompletionMessage"
PENDING_REASON = "a callback of this process is being delivered; retry shortly"
NOW = datetime(2026, 12, 10, tzinfo=UTC)


class Gate:
    """Callback sender: a message whose type is in ``held`` waits until that event is set.

    A message whose type is in ``failing`` is then answered ``500``, every other ``204``.
    """

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.held: dict[str, asyncio.Event] = {}
        self.failing: set[str] = set()

    async def __call__(self, url: str, document: dict[str, object]) -> int:
        type_name = str(document["@type"])
        self.calls.append(type_name)
        event = self.held.get(type_name)
        if event is not None:
            await event.wait()
        return 500 if type_name in self.failing else 204

    def hold(self, type_name: str) -> asyncio.Event:
        """Hold every later message of ``type_name``; return the event releasing them."""
        event = self.held[type_name] = asyncio.Event()
        return event

    async def entered(self, type_name: str) -> None:
        """Wait until a message of ``type_name`` has been sent."""
        async with asyncio.timeout(10):
            while type_name not in self.calls:
                await asyncio.sleep(0.001)


class Clock:
    """Settable provider clock, raising while ``failing``."""

    def __init__(self) -> None:
        self.now = NOW
        self.failing = False

    def __call__(self) -> datetime:
        if self.failing:
            raise RuntimeError("the clock failed")
        return self.now


def _provider(
    sender: Gate,
    state: DspStateHandler,
    *,
    automatic: bool = True,
    clock: Clock | None = None,
    authenticator: ConsumerAuthenticator | None = None,
    **limits: int,
) -> DspProvider:
    """A provider whose messages wait 30 s for a callback in flight, unless ``limits`` says otherwise."""
    return DspProvider(
        config(),
        publications=(DspPublicationRecord(dataset=ONE),),
        authenticator=authenticator or PartyAuthenticator(),
        automatic_progression=automatic,
        callback_sender=sender,
        limits={"pending_callback_wait_seconds": 30, **limits},  # type: ignore[typeddict-item]
        state=state,
        utc_clock=clock or Clock(),
        shutdown_drain=timedelta(seconds=1),  # a failed test leaves its held callback behind
    )


@pytest.fixture(params=["single-process", "multiprocess"])
def state(request: pytest.FixtureRequest) -> Iterator[DspStateHandler]:
    """A new state handler: in memory, or served by a state manager over its socket, pickling every value."""
    yield SingleProcessMemoryStateHandler() if request.param == "single-process" else served_handler()


def _verification(pid: str, consumer_pid: str = "n1") -> dict[str, object]:
    return _message("ContractAgreementVerificationMessage", providerPid=pid, consumerPid=consumer_pid)


async def _requested(provider: DspProvider, consumer_pid: str = "n1", consumer: str = ALICE) -> str:
    created = await provider.request_negotiation(_negotiation_request(consumer_pid), consumer=consumer)
    return str(created["providerPid"])


async def _finalized(provider: DspProvider, consumer_pid: str = "n1") -> str:
    """Drive a negotiation to ``FINALIZED`` automatically; return its agreement id."""
    pid = await _requested(provider, consumer_pid)
    await provider.drain_automatic()
    await provider.verify_agreement(pid, _verification(pid, consumer_pid), consumer=ALICE)
    await provider.drain_automatic()
    record = await provider._state.negotiation(pid)
    assert record.state == "FINALIZED" and record.agreement is not None
    return record.agreement.id


async def _waiting(provider: DspProvider, count: int = 1) -> None:
    """Wait until ``count`` consumer messages of ``provider`` wait for a callback in flight, for at most 10 s."""
    async with asyncio.timeout(10):
        while len(provider._callback_waits) < count:
            await asyncio.sleep(0.001)


def _assert_in_flight(error: pytest.ExceptionInfo[DspProtocolError]) -> None:
    assert isinstance(error.value, _RetryAfter)
    assert (error.value.status_code, error.value.code, error.value.detail) == (
        429,
        "service-unavailable",
        PENDING_REASON,
    )
    assert error.value.retry_after == 1


@pytest.mark.parametrize("receiving", ["owner", "other worker"])
def test_a_verification_sent_while_the_agreement_is_delivered_waits_and_succeeds(
    state: DspStateHandler, receiving: str
) -> None:
    async def exercise() -> None:
        sender = Gate()
        owner = _provider(sender, state)
        receiver = owner if receiving == "owner" else _provider(Gate(), state)
        release = sender.hold(AGREEMENT)
        pid = await _requested(owner)
        await sender.entered(AGREEMENT)
        verification = asyncio.create_task(receiver.verify_agreement(pid, _verification(pid), consumer=ALICE))
        await _waiting(receiver)
        assert (await state.negotiation(pid)).state == "REQUESTED"
        release.set()
        await verification
        assert receiver._callback_waits == set() and receiver._callback_waiters == {}
        await receiver.drain_automatic()
        await owner.drain_automatic()
        assert (await state.negotiation(pid)).state == "FINALIZED"

    asyncio.run(exercise())


@pytest.mark.parametrize(
    ("message", "state_after"),
    [
        ("TransferCompletionMessage", "COMPLETED"),
        ("TransferSuspensionMessage", "SUSPENDED"),
        ("TransferTerminationMessage", "TERMINATED"),
    ],
)
def test_a_transfer_message_sent_while_the_start_is_delivered_waits_and_succeeds(
    state: DspStateHandler, message: str, state_after: str
) -> None:
    async def exercise() -> None:
        sender = Gate()
        provider = _provider(sender, state)
        agreement = await _finalized(provider)
        release = sender.hold(START)
        created = await provider.request_transfer(_transfer_request(agreement), consumer=ALICE)
        pid = str(created["providerPid"])
        await sender.entered(START)
        receive = {
            "TransferCompletionMessage": provider.receive_transfer_completion,
            "TransferSuspensionMessage": provider.receive_transfer_suspension,
            "TransferTerminationMessage": provider.receive_transfer_termination,
        }[message]
        received = asyncio.create_task(
            receive(pid, _message(message, providerPid=pid, consumerPid="t1"), consumer=ALICE)
        )
        await _waiting(provider)
        release.set()
        await received
        await provider.drain_automatic()
        assert (await state.transfer(pid)).state == state_after

    asyncio.run(exercise())


def test_a_resume_sent_while_the_provider_suspension_is_delivered_waits_and_succeeds(state: DspStateHandler) -> None:
    async def exercise() -> None:
        sender = Gate()
        provider = _provider(sender, state)
        agreement = await _finalized(provider)
        created = await provider.request_transfer(_transfer_request(agreement), consumer=ALICE)
        pid = str(created["providerPid"])
        await provider.drain_automatic()
        release = sender.hold(SUSPENSION)
        suspension = asyncio.create_task(provider.suspend_transfer(pid))
        await sender.entered(SUSPENSION)
        resume = asyncio.create_task(
            provider.resume_transfer(pid, _message(START, providerPid=pid, consumerPid="t1"), consumer=ALICE)
        )
        await _waiting(provider)
        release.set()
        await suspension
        await resume
        assert (await state.transfer(pid)).state == "STARTED"

    asyncio.run(exercise())


@pytest.mark.parametrize("message", ["ContractRequestMessage", "ContractNegotiationEventMessage"])
def test_a_consumer_answer_sent_while_a_manual_offer_is_delivered_waits_and_succeeds(
    state: DspStateHandler, message: str
) -> None:
    async def exercise() -> None:
        sender = Gate()
        provider = _provider(sender, state, automatic=False)
        pid = await _requested(provider)
        release = sender.hold(OFFERED)
        offer = asyncio.create_task(provider.send_offer(pid))
        await sender.entered(OFFERED)
        if message == "ContractRequestMessage":
            document = _message(message, providerPid=pid, consumerPid="n1", offer=OFFER)
            answer = asyncio.create_task(provider.counter_request(pid, document, consumer=ALICE))
        else:
            document = _message(message, providerPid=pid, consumerPid="n1", eventType="ACCEPTED")
            answer = asyncio.create_task(provider.negotiation_event(pid, document, consumer=ALICE))
        await _waiting(provider)
        release.set()
        await offer
        await answer
        expected = "REQUESTED" if message == "ContractRequestMessage" else "ACCEPTED"
        assert (await state.negotiation(pid)).state == expected

    asyncio.run(exercise())


def test_a_message_whose_callback_fails_meanwhile_is_an_invalid_transition(state: DspStateHandler) -> None:
    async def exercise() -> None:
        sender = Gate()
        provider = _provider(sender, state)
        release = sender.hold(AGREEMENT)
        sender.failing.add(AGREEMENT)
        pid = await _requested(provider)
        await sender.entered(AGREEMENT)
        verification = asyncio.create_task(provider.verify_agreement(pid, _verification(pid), consumer=ALICE))
        await _waiting(provider)
        release.set()
        with pytest.raises(DspProtocolError) as refused:
            await verification
        assert (refused.value.status_code, refused.value.code) == (400, "invalid-transition")
        await provider.drain_automatic()
        assert (await state.negotiation(pid)).state == "TERMINATED"

    asyncio.run(exercise())


def test_a_second_message_for_a_process_already_waiting_is_refused_at_once(state: DspStateHandler) -> None:
    async def exercise() -> None:
        sender = Gate()
        provider = _provider(sender, state)
        release = sender.hold(AGREEMENT)
        pid = await _requested(provider)
        await sender.entered(AGREEMENT)
        first = asyncio.create_task(provider.verify_agreement(pid, _verification(pid), consumer=ALICE))
        await _waiting(provider)
        with pytest.raises(DspProtocolError) as refused:
            await asyncio.wait_for(provider.verify_agreement(pid, _verification(pid), consumer=ALICE), 10)
        _assert_in_flight(refused)
        assert not first.done()
        release.set()
        await first
        await provider.drain_automatic()
        assert (await state.negotiation(pid)).state == "FINALIZED"

    asyncio.run(exercise())


def test_a_party_beyond_its_waiting_messages_is_refused_at_once_and_others_still_wait() -> None:
    async def exercise() -> None:
        sender = Gate()
        provider = _provider(sender, SingleProcessMemoryStateHandler(), pending_callback_waiters_per_party=1)
        release = sender.hold(AGREEMENT)
        pids = {
            name: await _requested(provider, name, consumer)
            for name, consumer in (("n1", ALICE), ("n2", ALICE), ("n3", BOB))
        }
        async with asyncio.timeout(10):
            while sender.calls.count(AGREEMENT) < 3:
                await asyncio.sleep(0.001)
        first = asyncio.create_task(provider.verify_agreement(pids["n1"], _verification(pids["n1"]), consumer=ALICE))
        await _waiting(provider)
        with pytest.raises(DspProtocolError) as refused:
            await asyncio.wait_for(
                provider.verify_agreement(pids["n2"], _verification(pids["n2"], "n2"), consumer=ALICE), 10
            )
        _assert_in_flight(refused)
        other = asyncio.create_task(
            provider.verify_agreement(pids["n3"], _verification(pids["n3"], "n3"), consumer=BOB)
        )
        await _waiting(provider, 2)
        assert provider._callback_waiters == {ALICE: 1, BOB: 1}
        release.set()
        await first
        await other
        await provider.drain_automatic()
        states = [(await provider._state.negotiation(pid)).state for pid in pids.values()]
        assert states == ["FINALIZED", "AGREED", "FINALIZED"]

    asyncio.run(exercise())


def _assert_retry_after_1(response, kind: str) -> None:  # type: ignore[no-untyped-def]
    assert response.status_code == 429, response.text
    assert response.headers["retry-after"] == "1"
    document = response.json()
    assert document["@type"] == ("ContractNegotiationError" if kind == "negotiation" else "TransferError")
    assert (document["code"], document["reason"]) == ("service-unavailable", [PENDING_REASON])


def test_over_http_a_callback_held_past_the_bound_answers_429_with_retry_after_1() -> None:
    sender = Gate()
    provider = _provider(sender, SingleProcessMemoryStateHandler(), pending_callback_wait_seconds=1)
    alice = as_party("alice")
    with TestClient(create_dsp_app(provider), base_url=BASE) as client:
        portal = client.portal
        assert portal is not None

        def call[T](step: Callable[[], Awaitable[T]]) -> T:
            return portal.call(step)

        release = portal.call(_hold, sender, AGREEMENT)
        created = client.post("/2025-1/negotiations/request", json=_negotiation_request("n1"), headers=alice)
        assert created.status_code == 201, created.text
        pid = created.json()["providerPid"]
        call(lambda: sender.entered(AGREEMENT))
        path = f"/2025-1/negotiations/{pid}/agreement/verification"
        _assert_retry_after_1(client.post(path, json=_verification(pid), headers=alice), "negotiation")
        portal.call(release.set)
        call(provider.drain_automatic)
        assert client.post(path, json=_verification(pid), headers=alice).status_code == 200
        call(provider.drain_automatic)
        agreement = call(lambda: provider._state.negotiation(pid)).agreement
        assert agreement is not None

        release = call(lambda: _hold(sender, START))
        created = client.post("/2025-1/transfers/request", json=_transfer_request(agreement.id), headers=alice)
        assert created.status_code == 201, created.text
        transfer = created.json()["providerPid"]
        call(lambda: sender.entered(START))
        completion = _message("TransferCompletionMessage", providerPid=transfer, consumerPid="t1")
        path = f"/2025-1/transfers/{transfer}/completion"
        _assert_retry_after_1(client.post(path, json=completion, headers=alice), "transfer")
        assert client.get(f"/2025-1/transfers/{transfer}", headers=alice).json()["state"] == "REQUESTED"
        portal.call(release.set)
        call(provider.drain_automatic)
        assert client.post(path, json=completion, headers=alice).status_code == 200
        assert client.get(f"/2025-1/transfers/{transfer}", headers=alice).json()["state"] == "COMPLETED"


async def _hold(sender: Gate, type_name: str) -> asyncio.Event:
    """Hold messages of ``type_name`` with an event made in the application's event loop."""
    return sender.hold(type_name)


def test_a_resume_whose_agreement_is_terminated_while_it_waits_is_refused(state: DspStateHandler) -> None:
    """The agreement is read again after the wait: its finalization failed meanwhile, terminating it."""

    async def exercise() -> None:
        sender = Gate()
        provider = _provider(sender, state, automatic=False)
        pid = await _requested(provider)
        await provider.send_agreement(pid)
        await provider.verify_agreement(pid, _verification(pid), consumer=ALICE)
        finalization_released = sender.hold(FINALIZATION)
        sender.failing.add(FINALIZATION)
        finalization = asyncio.create_task(provider.finalize_negotiation(pid))
        await sender.entered(FINALIZATION)
        negotiation = await state.negotiation(pid)
        assert negotiation.agreement is not None and negotiation.finalization_attempted  # valid from now on
        created = await provider.request_transfer(_transfer_request(negotiation.agreement.id), consumer=ALICE)
        transfer = str(created["providerPid"])
        await provider.start_transfer(transfer)
        suspension_released = sender.hold(SUSPENSION)
        suspension = asyncio.create_task(provider.suspend_transfer(transfer))
        await sender.entered(SUSPENSION)
        resume = asyncio.create_task(
            provider.resume_transfer(transfer, _message(START, providerPid=transfer, consumerPid="t1"), consumer=ALICE)
        )
        await _waiting(provider)
        finalization_released.set()
        with pytest.raises(DspProtocolError):
            await finalization
        await provider.drain_automatic()
        assert (await state.negotiation(pid)).state == "TERMINATED"
        suspension_released.set()
        await suspension
        with pytest.raises(DspProtocolError) as refused:
            await resume
        assert (refused.value.status_code, refused.value.code) == (400, "invalid-agreement")
        assert (await state.transfer(transfer)).state == "SUSPENDED"

    asyncio.run(exercise())


def _accounting(provider: DspProvider) -> tuple[int, frozenset[str]]:
    """The scheduler's live pending-callback count and the claims the provider holds."""
    return provider._scheduler().total, frozenset(provider._held_claims)


def _assert_no_waiter(provider: DspProvider) -> None:
    assert (provider._callback_waits, provider._callback_waiters) == (set(), {})


@pytest.mark.parametrize("cancellation", ["task", "anyio"])
def test_a_message_cancelled_while_it_waits_leaves_no_waiter_behind(cancellation: str) -> None:
    async def exercise() -> None:
        sender = Gate()
        provider = _provider(sender, SingleProcessMemoryStateHandler())
        release = sender.hold(AGREEMENT)
        pid = await _requested(provider)
        await sender.entered(AGREEMENT)
        before = _accounting(provider)
        if cancellation == "task":
            verification = asyncio.create_task(provider.verify_agreement(pid, _verification(pid), consumer=ALICE))
            await _waiting(provider)
            verification.cancel()
            with pytest.raises(asyncio.CancelledError):
                await verification
        else:
            with anyio.move_on_after(0.2) as scope:
                await provider.verify_agreement(pid, _verification(pid), consumer=ALICE)
            assert scope.cancelled_caught
        _assert_no_waiter(provider)
        assert _accounting(provider) == before
        release.set()
        await provider.drain_automatic()
        assert (await provider._state.negotiation(pid)).state == "AGREED"

    asyncio.run(exercise())


@pytest.mark.parametrize("outcome", ["committed", "timed out", "cancelled"])
def test_a_verification_waiting_to_commit_gives_back_its_admission_and_claim(outcome: str) -> None:
    """The verification waits in its receive, holding its finalization's admission and claim, which it gives back."""

    async def exercise() -> None:
        sender = Gate()
        bound = 1 if outcome == "timed out" else 30
        provider = _provider(sender, SingleProcessMemoryStateHandler(), pending_callback_wait_seconds=bound)
        pid = await _requested(provider)
        await provider.drain_automatic()
        release = sender.hold(TERMINATION)
        before = _accounting(provider)
        claim = provider._claim
        terminations: list[asyncio.Task[None]] = []

        async def claiming(action: str) -> str:
            minted = await claim(action)
            if action == "finalized":  # just before the receive: a provider termination is now in flight
                terminations.append(asyncio.create_task(provider.terminate_negotiation(pid)))
                await sender.entered(TERMINATION)
            return minted

        provider._claim = claiming  # type: ignore[method-assign]
        verification = asyncio.create_task(provider.verify_agreement(pid, _verification(pid), consumer=ALICE))
        await _waiting(provider)
        total, claims = _accounting(provider)
        assert total == before[0] + 1 and len(claims - before[1]) == 1
        if outcome == "committed":
            release.set()
            with pytest.raises(DspProtocolError) as refused:
                await verification
            assert (refused.value.status_code, refused.value.code) == (400, "invalid-transition")
        elif outcome == "timed out":
            with pytest.raises(DspProtocolError) as refused:
                await verification
            _assert_in_flight(refused)
        else:
            verification.cancel()
            with pytest.raises(asyncio.CancelledError):
                await verification
        _assert_no_waiter(provider)
        assert _accounting(provider) == before
        release.set()
        await terminations[0]
        await provider.drain_automatic()
        assert (await provider._state.negotiation(pid)).state == "TERMINATED"

    asyncio.run(exercise())


@pytest.mark.parametrize("kind", ["negotiation", "transfer"])
def test_a_termination_that_waited_for_the_providers_termination_succeeds(kind: str) -> None:
    async def exercise() -> None:
        sender = Gate()
        provider = _provider(sender, SingleProcessMemoryStateHandler())
        if kind == "negotiation":
            pid = await _requested(provider)
            await provider.drain_automatic()
            release = sender.hold(TERMINATION)
            provider_termination = asyncio.create_task(provider.terminate_negotiation(pid))
            await sender.entered(TERMINATION)
            message = _message(TERMINATION, providerPid=pid, consumerPid="n1", code="c", reason=["r"])
            receive = provider.receive_negotiation_termination
            read: Callable[[str], Awaitable[NegotiationRecord | TransferRecord]] = provider._state.negotiation
        else:
            agreement = await _finalized(provider)
            created = await provider.request_transfer(_transfer_request(agreement), consumer=ALICE)
            pid = str(created["providerPid"])
            await provider.drain_automatic()
            release = sender.hold(TRANSFER_TERMINATION)
            provider_termination = asyncio.create_task(provider.terminate_transfer(pid))
            await sender.entered(TRANSFER_TERMINATION)
            message = _message(TRANSFER_TERMINATION, providerPid=pid, consumerPid="t1", code="c", reason=["r"])
            receive = provider.receive_transfer_termination
            read = provider._state.transfer
        termination = asyncio.create_task(receive(pid, message, consumer=ALICE))
        await _waiting(provider)
        release.set()
        await provider_termination
        await termination  # answered as a repeated termination
        assert (await read(pid)).state == "TERMINATED"
        # Without a wait, a termination of a terminated process is still an invalid transition.
        with pytest.raises(DspProtocolError) as refused:
            await receive(pid, message, consumer=ALICE)
        assert (refused.value.status_code, refused.value.code) == (400, "invalid-transition")

    asyncio.run(exercise())


@pytest.mark.parametrize("kind", ["negotiation", "transfer"])
def test_a_termination_that_waited_for_another_terminal_transition_is_still_invalid(kind: str) -> None:
    """Only a process that the wait leaves terminated answers a waited termination as a repeated one."""

    async def exercise() -> None:
        sender = Gate()
        provider = _provider(sender, SingleProcessMemoryStateHandler())
        provider_step: asyncio.Task[None] | None = None
        if kind == "negotiation":
            pid = await _requested(provider)
            await provider.drain_automatic()
            release = sender.hold(FINALIZATION)
            await provider.verify_agreement(pid, _verification(pid), consumer=ALICE)
            await sender.entered(FINALIZATION)
            message = _message(TERMINATION, providerPid=pid, consumerPid="n1", code="c", reason=["r"])
            receive = provider.receive_negotiation_termination
            read: Callable[[str], Awaitable[NegotiationRecord | TransferRecord]] = provider._state.negotiation
            settled = "FINALIZED"
        else:
            agreement = await _finalized(provider)
            created = await provider.request_transfer(_transfer_request(agreement), consumer=ALICE)
            pid = str(created["providerPid"])
            await provider.drain_automatic()
            release = sender.hold(COMPLETION)
            provider_step = asyncio.create_task(provider.complete_transfer(pid))
            await sender.entered(COMPLETION)
            message = _message(TRANSFER_TERMINATION, providerPid=pid, consumerPid="t1", code="c", reason=["r"])
            receive = provider.receive_transfer_termination
            read = provider._state.transfer
            settled = "COMPLETED"
        termination = asyncio.create_task(receive(pid, message, consumer=ALICE))
        await _waiting(provider)
        release.set()
        if provider_step is not None:
            await provider_step
        await provider.drain_automatic()
        with pytest.raises(DspProtocolError) as refused:
            await termination
        assert (refused.value.status_code, refused.value.code) == (400, "invalid-transition")
        assert (await read(pid)).state == settled

    asyncio.run(exercise())


def test_a_resume_that_waits_to_commit_checks_the_agreement_again_before_each_try() -> None:
    """A callback starting after the resume's admission makes it wait in its receive, which reads the agreement again."""

    async def exercise() -> None:
        sender = Gate()
        state = SingleProcessMemoryStateHandler()
        provider = _provider(sender, state, automatic=False, pending_callback_wait_seconds=5)
        pid = await _requested(provider)
        await provider.send_agreement(pid)
        await provider.verify_agreement(pid, _verification(pid), consumer=ALICE)
        finalization_released = sender.hold(FINALIZATION)
        sender.failing.add(FINALIZATION)
        finalization = asyncio.create_task(provider.finalize_negotiation(pid))
        await sender.entered(FINALIZATION)
        negotiation = await state.negotiation(pid)
        assert negotiation.agreement is not None
        created = await provider.request_transfer(_transfer_request(negotiation.agreement.id), consumer=ALICE)
        transfer = str(created["providerPid"])
        await provider.start_transfer(transfer)
        await provider.suspend_transfer(transfer)
        termination_released = sender.hold(TRANSFER_TERMINATION)
        terminations: list[asyncio.Task[None]] = []
        admitting = provider._admitting

        async def admitting_then_terminating(*args: Any, **kwargs: Any) -> Any:
            admitted = await admitting(*args, **kwargs)
            terminations.append(asyncio.create_task(provider.terminate_transfer(transfer)))
            await sender.entered(TRANSFER_TERMINATION)
            return admitted

        provider._admitting = admitting_then_terminating  # type: ignore[method-assign]
        resume = asyncio.create_task(
            provider.resume_transfer(transfer, _message(START, providerPid=transfer, consumerPid="t1"), consumer=ALICE)
        )
        await _waiting(provider)
        finalization_released.set()
        with pytest.raises(DspProtocolError):
            await finalization
        with pytest.raises(DspProtocolError) as refused:
            await resume
        assert (refused.value.status_code, refused.value.code) == (400, "invalid-agreement")
        assert not terminations[0].done()  # refused while the provider's termination is still in flight
        _assert_no_waiter(provider)
        termination_released.set()
        await terminations[0]
        assert (await state.transfer(transfer)).state == "TERMINATED"

    asyncio.run(exercise())


def test_a_failing_clock_while_a_message_waits_is_logged_once_and_skips_the_expiry_check(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def exercise() -> None:
        sender, clock = Gate(), Clock()
        provider = _provider(sender, SingleProcessMemoryStateHandler(), clock=clock)
        release = sender.hold(AGREEMENT)
        created = await provider.request_negotiation(
            _negotiation_request("n1"), consumer=ALICE, consumer_expires_at=NOW + timedelta(hours=1)
        )
        pid = str(created["providerPid"])
        await sender.entered(AGREEMENT)
        verification = asyncio.create_task(provider.verify_agreement(pid, _verification(pid), consumer=ALICE))
        await _waiting(provider)
        clock.failing = True
        await asyncio.sleep(0.2)  # several tries meet the failing clock
        clock.failing = False
        release.set()
        await verification
        failures = [record for record in caplog.records if "waited for a callback in flight" in record.getMessage()]
        assert len(failures) == 1 and failures[0].exc_info is not None
        await provider.drain_automatic()
        assert (await provider._state.negotiation(pid)).state in ("VERIFIED", "FINALIZED")

    asyncio.run(exercise())


def test_a_party_that_expires_while_its_message_waits_is_refused_as_expired() -> None:
    async def exercise() -> None:
        sender, clock = Gate(), Clock()
        expiry = NOW + timedelta(hours=1)
        provider = _provider(sender, SingleProcessMemoryStateHandler(), clock=clock)
        release = sender.hold(AGREEMENT)
        created = await provider.request_negotiation(
            _negotiation_request("n1"), consumer=ALICE, consumer_expires_at=expiry
        )
        pid = str(created["providerPid"])
        await sender.entered(AGREEMENT)
        verification = asyncio.create_task(provider.verify_agreement(pid, _verification(pid), consumer=ALICE))
        await _waiting(provider)
        clock.now = expiry
        release.set()
        with pytest.raises(DspProtocolError) as refused:
            await verification
        assert isinstance(refused.value, _AuthorizationExpired)
        assert (refused.value.status_code, refused.value.code) == (401, "authorization-expired")
        _assert_no_waiter(provider)
        await provider.drain_automatic()
        assert (await provider._state.negotiation(pid)).state == "AGREED"

    asyncio.run(exercise())


def test_over_http_a_party_expired_after_its_wait_gets_the_authenticators_challenge() -> None:
    """The waited answer is the gate's to the same token: the authenticator is asked about the request's own token."""
    sender, clock = Gate(), Clock()
    sessions = AnonymousSessions(key=bytes(32), lifetime=timedelta(hours=1), clock=clock)
    provider = _provider(sender, SingleProcessMemoryStateHandler(), clock=clock, authenticator=sessions)
    token = {"Authorization": f"Bearer {sessions.issue()}"}
    with TestClient(create_dsp_app(provider), base_url=BASE) as client, ThreadPoolExecutor(1) as pool:
        portal = client.portal
        assert portal is not None
        release = portal.call(_hold, sender, AGREEMENT)
        created = client.post("/2025-1/negotiations/request", json=_negotiation_request("n1"), headers=token)
        assert created.status_code == 201, created.text
        pid = created.json()["providerPid"]
        portal.call(sender.entered, AGREEMENT)
        path = f"/2025-1/negotiations/{pid}/agreement/verification"
        waited = pool.submit(client.post, path, json=_verification(pid), headers=token)
        portal.call(_waiting, provider)
        clock.now = NOW + timedelta(hours=1)  # the token's expiry, on the clock both read
        response = waited.result(timeout=10)
        gate = client.post(path, json=_verification(pid), headers=token)  # refused by the gate, never waiting
        assert response.status_code == gate.status_code == 401, response.text
        assert response.headers["www-authenticate"] == gate.headers["www-authenticate"]
        assert 'error="invalid_token"' in response.headers["www-authenticate"]
        assert response.json() == gate.json()
        assert response.json()["reason"] == ["the access token expired; obtain a new session"]
        portal.call(release.set)
        portal.call(provider.drain_automatic)


def test_the_wait_tries_again_with_growing_pauses_until_its_bound() -> None:
    """Over a 1 s bound, pauses from 10 ms doubling to 200 ms make about ten tries."""

    async def exercise() -> None:
        sender = Gate()
        state = SingleProcessMemoryStateHandler()
        provider = _provider(sender, state, pending_callback_wait_seconds=1)
        agreement = await _finalized(provider)
        release = sender.hold(START)
        created = await provider.request_transfer(_transfer_request(agreement), consumer=ALICE)
        pid = str(created["providerPid"])
        await sender.entered(START)
        tries: list[float] = []
        receive = state.receive_transfer

        async def counting(*args: Any, **kwargs: Any) -> TransferRecord:
            tries.append(time.monotonic())
            return await receive(*args, **kwargs)

        state.receive_transfer = counting  # type: ignore[method-assign]
        completion = _message("TransferCompletionMessage", providerPid=pid, consumerPid="t1")
        with pytest.raises(DspProtocolError) as refused:
            await provider.receive_transfer_completion(pid, completion, consumer=ALICE)
        _assert_in_flight(refused)
        assert 6 <= len(tries) <= 12, len(tries)  # a spin makes many more, a longer bound more
        assert tries[-1] - tries[0] >= 1.0
        release.set()
        await provider.drain_automatic()

    asyncio.run(exercise())


def test_a_bound_of_zero_refuses_at_once_and_a_negative_bound_is_invalid() -> None:
    async def exercise() -> None:
        sender = Gate()
        state = SingleProcessMemoryStateHandler()
        provider = _provider(sender, state, pending_callback_wait_seconds=0)
        assert provider.limits["pending_callback_wait_seconds"] == 0
        agreement = await _finalized(provider)
        release = sender.hold(START)
        created = await provider.request_transfer(_transfer_request(agreement), consumer=ALICE)
        pid = str(created["providerPid"])
        await sender.entered(START)
        tries: list[bool] = []
        receive = state.receive_transfer

        async def counting(*args: Any, **kwargs: Any) -> TransferRecord:
            tries.append(True)
            return await receive(*args, **kwargs)

        state.receive_transfer = counting  # type: ignore[method-assign]
        completion = _message("TransferCompletionMessage", providerPid=pid, consumerPid="t1")
        with pytest.raises(DspProtocolError) as refused:
            await provider.receive_transfer_completion(pid, completion, consumer=ALICE)
        _assert_in_flight(refused)
        assert len(tries) == 1  # refused without trying again
        _assert_no_waiter(provider)
        release.set()
        await provider.drain_automatic()

    asyncio.run(exercise())
    with pytest.raises(ValueError, match="must not be negative"):
        _provider(Gate(), SingleProcessMemoryStateHandler(), pending_callback_wait_seconds=-1)
    with pytest.raises(TypeError, match="must be an int"):
        _provider(Gate(), SingleProcessMemoryStateHandler(), pending_callback_wait_seconds=True)
