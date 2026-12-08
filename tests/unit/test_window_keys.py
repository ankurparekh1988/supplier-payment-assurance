"""A window runs only with the keys its data was made with: no silent rotation on a re-run."""

import base64
import json
from pathlib import Path

import pytest
from scripts.window import keys

PSEUDONYM = base64.b64encode(b"p" * 32).decode()
ENVELOPE = base64.b64encode(b"e" * 32).decode()


@pytest.fixture(autouse=True)
def _environment_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SPA_PSEUDONYM_KEY", PSEUDONYM)
    monkeypatch.setenv("SPA_ENVELOPE_KEY", ENVELOPE)


def _pinned(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> Path:
    assert keys.main(["fingerprint"]) == 0
    fingerprints = json.loads(capsys.readouterr().out)
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({"keys": fingerprints}))
    return manifest


def test_the_same_keys_pass_and_no_key_is_printed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    manifest = _pinned(tmp_path, capsys)
    assert keys.main(["check", "--manifest", str(manifest)]) == 0
    out = capsys.readouterr()
    assert PSEUDONYM not in out.out + out.err and ENVELOPE not in out.out + out.err


def test_a_changed_key_is_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    manifest = _pinned(tmp_path, capsys)
    monkeypatch.setenv("SPA_ENVELOPE_KEY", base64.b64encode(b"f" * 32).decode())
    assert keys.main(["check", "--manifest", str(manifest)]) == 1


def test_a_first_window_record_pins_its_keys_too(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    assert keys.main(["fingerprint"]) == 0
    record = tmp_path / "source.json"
    record.write_text(
        json.dumps({"source": "first", "key_fingerprints": json.loads(capsys.readouterr().out)})
    )
    assert keys.main(["check", "--record", str(record)]) == 0
    monkeypatch.setenv("SPA_PSEUDONYM_KEY", base64.b64encode(b"q" * 32).decode())
    assert keys.main(["check", "--record", str(record)]) == 1


def test_a_record_without_pinned_keys_is_refused(tmp_path: Path) -> None:
    record = tmp_path / "source.json"
    record.write_text(json.dumps({"source": "first"}))
    assert keys.main(["check", "--record", str(record)]) == 1
