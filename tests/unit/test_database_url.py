from spa.db.readiness import database_url_with_password


def test_separate_password_needs_no_escaping() -> None:
    url = database_url_with_password("postgresql+asyncpg://spa@db:5432/spa", "p@ss/w:rd")
    assert url.password == "p@ss/w:rd"
    assert (url.host, url.port, url.database, url.username) == ("db", 5432, "spa", "spa")


def test_separate_password_replaces_one_in_the_url() -> None:
    url = database_url_with_password("postgresql+asyncpg://spa:old@db/spa", "new")
    assert url.password == "new"


def test_url_password_kept_when_none_supplied() -> None:
    url = database_url_with_password("postgresql+asyncpg://spa:kept@db/spa", None)
    assert url.password == "kept"


def test_rendered_url_hides_the_password() -> None:
    url = database_url_with_password("postgresql+asyncpg://spa@db/spa", "hidden")
    assert "hidden" not in str(url)


def test_unparseable_url_fails_without_echoing_it() -> None:
    import pytest

    with pytest.raises(ValueError) as excinfo:
        database_url_with_password("not a url with secret-pw", None)
    assert "secret-pw" not in str(excinfo.value)
    assert excinfo.value.__cause__ is None
