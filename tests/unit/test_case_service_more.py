"""Decision unknown commit and result code (final review)."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from uuid import UUID, uuid4

from spa.app.cases import CaseService, StoredDecision, request_digest
from spa.app.lifecycle import Gate, LocalOpenWindow, RunMode
from spa.domain.cases import Decision
from tests.unit.test_case_service import CASE, NOW, FakeAuthorized, FakeIdentity, FakeTx


class CommitFails(FakeIdentity):
    """The first decision's commit fails after the work; later transactions succeed."""

    def __init__(self, tx: FakeTx) -> None:
        super().__init__(tx, NOW)
        self.first = True

    @asynccontextmanager
    async def authorize(self, *args: Any) -> AsyncIterator[FakeAuthorized]:
        async with super().authorize(*args) as authorized:
            yield authorized
        if self.first and "insert_decision" in self.tx.calls:
            self.first = False
            raise ConnectionError("commit lost")


async def test_an_unknown_decision_commit_is_read_back_once_and_replayed_if_it_landed() -> None:
    tx = FakeTx()
    identity = CommitFails(tx)
    service = CaseService(identity, Gate(LocalOpenWindow(), RunMode.NORMAL))  # type: ignore[arg-type]
    key = uuid4()
    digest = request_digest(CASE, "NOT_DUPLICATE", 1, 1)

    async def found(*args: Any) -> StoredDecision | None:
        tx.calls.append("find_decision")
        if tx.calls.count("find_decision") == 1:
            return None  # the first attempt, before its insert
        return StoredDecision(UUID(int=11), CASE, digest)  # the readback: it committed

    tx.find_decision = found  # type: ignore[method-assign]
    result = await service.decide("t", None, CASE, Decision.NOT_DUPLICATE, 1, 1, key)
    assert result.replayed and tx.calls.count("insert_decision") == 1
    assert result.decision == "NOT_DUPLICATE" and result.final is True
