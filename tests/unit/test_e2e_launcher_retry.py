"""The e2e launcher's reset retries a deadlock with a closing page's last read."""

import pytest
from sqlalchemy.exc import DBAPIError

from tests.e2e.launcher import retry_deadlock


class _PgError(Exception):
    def __init__(self, sqlstate: str) -> None:
        super().__init__(sqlstate)
        self.sqlstate = sqlstate


def _error(sqlstate: str) -> DBAPIError:
    return DBAPIError("TRUNCATE ...", None, _PgError(sqlstate))


async def test_a_deadlock_is_retried_until_the_step_succeeds() -> None:
    calls = 0

    async def step() -> str:
        nonlocal calls
        calls += 1
        if calls < 3:
            raise _error("40P01")
        return "done"

    assert await retry_deadlock(step, attempts=3) == "done"
    assert calls == 3


async def test_a_deadlock_on_every_attempt_still_fails() -> None:
    async def step() -> None:
        raise _error("40P01")

    with pytest.raises(DBAPIError):
        await retry_deadlock(step, attempts=3)


async def test_any_other_database_error_is_not_retried() -> None:
    calls = 0

    async def step() -> None:
        nonlocal calls
        calls += 1
        raise _error("23505")

    with pytest.raises(DBAPIError):
        await retry_deadlock(step, attempts=3)
    assert calls == 1
