"""Deploy and teardown steps run as written, with az and Terraform stubbed: what they conclude."""

import base64
import itertools
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO = Path(__file__).resolve().parents[2]
WORKFLOWS = REPO / ".github" / "workflows"
BASH = shutil.which("bash")
needs_bash = pytest.mark.skipif(BASH is None, reason="needs bash")


def _load(path: Path) -> dict[Any, Any]:
    # PyYAML reads the "on:" key as True.
    return dict(yaml.safe_load(path.read_text(encoding="utf-8")))


def _step(steps: list[dict[str, Any]], key: str, value: str) -> dict[str, Any]:
    return next(step for step in steps if step.get(key) == value)


def _run(
    script: str, tmp_path: Path, env: dict[str, str], stubs: dict[str, str]
) -> tuple[int, dict[str, str], str]:
    """Run a step's script the way Actions does, with the named commands stubbed."""
    assert "${{" not in script, "expressions belong in the step's env, not its script"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    for name, body in stubs.items():
        stub = bin_dir / name
        stub.write_text(f"#!/usr/bin/env bash\n{body}\n", encoding="utf-8", newline="\n")
        stub.chmod(0o755)
    names = ("GITHUB_OUTPUT", "GITHUB_STEP_SUMMARY", "GITHUB_ENV")
    files = {k: tmp_path / k.lower() for k in names}
    for path in files.values():
        path.write_text("", encoding="utf-8")
    full_env = {
        **os.environ,
        **{k: str(v) for k, v in files.items()},
        "RUNNER_TEMP": str(tmp_path),
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        **env,
    }
    done = subprocess.run(  # noqa: S603
        [str(BASH), "--noprofile", "--norc", "-eo", "pipefail", "-c", script],
        cwd=REPO,
        env=full_env,
        capture_output=True,
        text=True,
        check=False,
    )
    outputs = dict(
        line.split("=", 1)
        for line in files["GITHUB_OUTPUT"].read_text(encoding="utf-8").splitlines()
        if "=" in line
    )
    return done.returncode, outputs, done.stdout + files["GITHUB_STEP_SUMMARY"].read_text()


SETUP = _load(REPO / ".github" / "actions" / "terraform-setup" / "action.yml")
EXPORT = _step(SETUP["runs"]["steps"], "name", "Export settings")


@needs_bash
@pytest.mark.parametrize(
    ("settings", "tf_vars"),
    [('{"TF_VAR_alert_email": "a@b.c"}', "{}"), ("{}", '{"alert_email": "a@b.c"}')],
)
def test_settings_or_vars_holding_the_alert_address_are_refused(
    tmp_path: Path, settings: str, tf_vars: str
) -> None:
    code, _, _ = _run(EXPORT["run"], tmp_path, {"SETTINGS": settings, "VARS": tf_vars}, {})
    assert code != 0
    assert (tmp_path / "github_env").read_text(encoding="utf-8") == ""


@needs_bash
def test_ordinary_settings_are_exported(tmp_path: Path) -> None:
    code, _, _ = _run(EXPORT["run"], tmp_path, {"SETTINGS": '{"A": "1"}', "VARS": "{}"}, {})
    assert code == 0
    assert "A=1" in (tmp_path / "github_env").read_text(encoding="utf-8")


def test_only_the_plan_step_receives_the_alert_secret() -> None:
    plan = _step(_load(WORKFLOWS / "terraform.yml")["jobs"]["plan"]["steps"], "id", "plan")
    assert plan["env"]["TF_VAR_alert_email"] == "${{ secrets.ALERT_EMAIL }}"
    uses = [p for p in WORKFLOWS.glob("*.yml") if "ALERT_EMAIL" in p.read_text(encoding="utf-8")]
    assert uses == [WORKFLOWS / "terraform.yml"]
    assert (WORKFLOWS / "terraform.yml").read_text(encoding="utf-8").count("ALERT_EMAIL") == 2


# The platform is planned in Actions, whose step summary shows the plan publicly. The bootstrap
# is planned and applied only on the owner's workstation, so its plans never reach a log.
@pytest.mark.parametrize(
    "path", ["infra/deployments/platform/variables.tf", "infra/stacks/platform/variables.tf"]
)
def test_the_alert_address_is_sensitive_wherever_ci_plans_it(path: str) -> None:
    text = (REPO / path).read_text(encoding="utf-8")
    block = re.search(r'variable "alert_email" \{(.*?)\n\}', text, re.DOTALL)
    assert block and re.search(r"^\s*sensitive\s*=\s*true\s*$", block.group(1), re.MULTILINE)


_DIRECT_SCRIPT = re.compile(r"(?:^|[\s;&|(\"])(?<!bash )(?<!source )((?:\./)?scripts/[\w./-]+\.sh)")


def _scripts_run_directly() -> set[str]:
    """Every repository script a workflow or action step runs as a command."""
    found: set[str] = set()
    files = [*WORKFLOWS.glob("*.yml"), *(REPO / ".github" / "actions").glob("*/action.yml")]
    for path in files:
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.lstrip().startswith("#"):
                continue
            found |= {m.removeprefix("./") for m in _DIRECT_SCRIPT.findall(line)}
    return found


def test_every_script_a_workflow_runs_directly_is_committed_executable() -> None:
    direct = _scripts_run_directly()
    assert "scripts/terraform.sh" in direct  # the scan sees the known direct call
    listed = subprocess.run(  # noqa: S603
        ["git", "ls-files", "-s", "--", *sorted(direct)],  # noqa: S607
        cwd=REPO,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.splitlines()
    modes = {line.split("\t")[1]: line.split()[0] for line in listed}
    assert set(modes) == direct  # every one is tracked
    assert {path for path, mode in modes.items() if mode != "100755"} == set()


# The Azure CLI as it answers: `acr manifest show` returns the manifest body, which has no
# `digest` field (so `--query digest` prints nothing); `show-metadata` carries the digest.
_ACR = """
case "$1 $2 $3" in
  "acr import "*) exit 0 ;;
  "acr manifest show-metadata") echo "$DIGEST" ;;
  "acr manifest show") echo "" ;;
  *) echo "unexpected az $*" >&2; exit 9 ;;
esac
"""


@needs_bash
def test_the_import_confirms_the_digest_the_registry_actually_reports(tmp_path: Path) -> None:
    steps = _load(WORKFLOWS / "deploy.yml")["jobs"]["import"]["steps"]
    script = _step(steps, "name", "Import the image by digest, then confirm it")["run"]
    digest = "sha256:" + "a" * 64
    env = {
        "OUTPUTS": '{"registry_name": "acrspa"}',
        "DIGEST": digest,
        "GH_TOKEN": "token",
        "IMAGE": "ghcr.io/owner/supplier-payment-assurance",
        "GITHUB_ACTOR": "actor",
    }
    code, _, _ = _run(script, tmp_path, env, {"az": _ACR})
    assert code == 0
    # A different digest in the registry still refuses.
    wrong = _ACR.replace('echo "$DIGEST"', 'echo "sha256:' + "b" * 64 + '"')
    code, _, shown = _run(script, tmp_path, env, {"az": wrong})
    assert code == 1 and "doesn't match" in shown


# --- one owner approval per dispatched run --------------------------------------------------

_DISPATCHED = ("deploy.yml", "teardown.yml", "hosted-run.yml")


def _needs(job: dict[str, Any]) -> list[str]:
    needs = job.get("needs") or []
    return [needs] if isinstance(needs, str) else list(needs)


def _ancestors(jobs: dict[str, Any], name: str) -> set[str]:
    """Every job upstream of ``name``."""
    found: set[str] = set()
    pending = _needs(jobs[name])
    while pending:
        upstream = pending.pop()
        if upstream not in found:
            found.add(upstream)
            pending.extend(_needs(jobs[upstream]))
    return found


@pytest.mark.parametrize("workflow", _DISPATCHED)
def test_a_dispatched_run_waits_for_one_approval_then_runs(workflow: str) -> None:
    jobs = _load(WORKFLOWS / workflow)["jobs"]
    gated = [name for name, job in jobs.items() if job.get("environment") == "dev-approve"]
    assert gated == ["approve"]
    assert _needs(jobs["approve"]) == [] and "if" not in jobs["approve"]
    # Everything else, applies included, follows that single approval.
    unapproved = [n for n in jobs if n != "approve" and "approve" not in _ancestors(jobs, n)]
    assert unapproved == []


def test_only_the_approve_jobs_wait_for_the_owner() -> None:
    for path in WORKFLOWS.glob("*.yml"):
        for name, job in _load(path)["jobs"].items():
            if job.get("environment") == "dev-approve":
                assert path.name in _DISPATCHED and name == "approve", f"{path.name}:{name}"


_NO_SUBSCRIPTION = ("AZURE_CLIENT_ID_MIGRATE",)


def test_identities_without_a_subscription_role_sign_in_at_tenant_level() -> None:
    # The migrator only needs a database token; azure/login fails without a subscription
    # unless it's told none is expected.
    found = []
    for path in WORKFLOWS.glob("*.yml"):
        for name, job in _load(path)["jobs"].items():
            for step in job.get("steps", []):
                if not str(step.get("uses", "")).startswith("azure/login@"):
                    continue
                inputs = step.get("with", {})
                if any(i in str(inputs.get("client-id")) for i in _NO_SUBSCRIPTION):
                    found.append(f"{path.name}:{name}")
                    assert inputs.get("allow-no-subscriptions") is True, f"{path.name}:{name}"
                    assert "subscription-id" not in inputs, f"{path.name}:{name}"
    assert len(found) == 5  # deploy: database, migrate, open; hosted-run: seed, foreign-case


@pytest.mark.parametrize("workflow", sorted(p.name for p in WORKFLOWS.glob("*.yml")))
def test_every_workflow_runs_steps_with_pipefail(workflow: str) -> None:
    # Without "shell: bash", Actions runs "bash -e" with no pipefail: a failed command piped
    # into a succeeding one would pass.
    assert _load(WORKFLOWS / workflow).get("defaults", {}).get("run", {}).get("shell") == "bash"


# --- deploy: one approved chain; nothing deleted; a started database only migrates --------------

DEPLOY = _load(WORKFLOWS / "deploy.yml")["jobs"]
TEARDOWN = _load(WORKFLOWS / "teardown.yml")["jobs"]


def test_the_deploy_is_one_chain_from_the_tested_image_to_the_smoke_test() -> None:
    order = ["approve", "verify", "running", "infra", "import", "apps", "database", "smoke"]
    for upstream, downstream in itertools.pairwise(order):
        assert upstream in _ancestors(DEPLOY, downstream), f"{upstream} before {downstream}"
    # The one-time start runs only for a database that isn't started.
    assert DEPLOY["provision"]["if"] == "needs.database.outputs.started == 'false'"
    for job in ("migrate", "startup", "open", "api-login"):
        assert "provision" in _ancestors(DEPLOY, job)


def test_no_workflow_restores_proves_or_reaps() -> None:
    names = {p.name for p in WORKFLOWS.glob("*.yml")}
    assert names == {
        "ci.yml", "deploy.yml", "hosted-run.yml", "ledger-snapshot.yml", "teardown.yml",
        "terraform.yml",
    }  # fmt: skip
    text = "\n".join(p.read_text(encoding="utf-8") for p in WORKFLOWS.glob("*.yml"))
    assert not re.search(r"checkpoint proof|live-inventory|reaper|expires_at|window_epoch", text)


_STATE = _step(DEPLOY["database"]["steps"], "id", "state")["run"]
_DB_ENV = {
    "OUTPUTS": '{"hosted_target": {"fqdn": "psql.example", "database": "spa"}}',
    "AZURE_CLIENT_ID": "client",
    "AZURE_TENANT_ID": "tenant",
}


def _uv(state: str) -> str:
    # `uv run --no-sync python -m spa.db.window state` prints the state; migrate is recorded.
    return f"""case "$*" in
  *"spa.db.window state"*) {state} ;;
  *"spa.db.migrate upgrade head"*) echo migrated >> "$RUNNER_TEMP/calls" ;;
  *) echo "unexpected uv $*" >&2; exit 9 ;;
esac"""


@needs_bash
def test_an_open_database_only_migrates(tmp_path: Path) -> None:
    uv = _uv('echo "window OPEN epoch=019b0000-0000-7000-8000-000000000001 seq=4"')
    code, outputs, _ = _run(_STATE, tmp_path, _DB_ENV, {"uv": uv})
    assert code == 0 and outputs["started"] == "true"
    assert (tmp_path / "calls").read_text(encoding="utf-8").split() == ["migrated"]


@needs_bash
@pytest.mark.parametrize(
    "state",
    ['echo "refused: no window" >&2; exit 1', 'echo "window RESTORING epoch=x seq=1"'],
    ids=["unreadable", "not open"],
)
def test_any_other_database_gets_the_one_time_start(tmp_path: Path, state: str) -> None:
    code, outputs, _ = _run(_STATE, tmp_path, _DB_ENV, {"uv": _uv(state)})
    assert code == 0 and outputs["started"] == "false"
    assert not (tmp_path / "calls").exists()


def test_the_smoke_test_follows_either_path() -> None:
    condition = DEPLOY["smoke"]["if"]
    assert "needs.database.outputs.started == 'true'" in condition
    assert "needs.api-login.result == 'success'" in condition


# --- terraform: an ordinary plan is guarded; teardown drops the database admin first ---------

_PLAN = _step(_load(WORKFLOWS / "terraform.yml")["jobs"]["plan"]["steps"], "id", "plan")["run"]
_ADMIN = "module.platform.azurerm_postgresql_flexible_server_active_directory_administrator.deploy"
_GROUP_ID = "/subscriptions/s1/resourceGroups/rg-spa-dev-uks"
_SERVER = "providers/Microsoft.DBforPostgreSQL/flexibleServers/psql"
_ADMIN_ID = f"{_GROUP_ID}/{_SERVER}/administrators/a"
_TF = f"""echo "$*" >> "$RUNNER_TEMP/calls"
case "$2 $3" in
  "state list") echo '{_ADMIN}' ;;
  "state show") echo '  id = "'"${{ADMIN_ID:-{_ADMIN_ID}}}"'"' ;;
  "output -json")
    echo '{{"resource_group_name": {{"value": "'"${{STATE_RG:-rg-spa-dev-uks}}"'"}}}}' ;;
esac
for arg in "$@"; do [[ "$arg" == -out=* ]] && echo plan > "${{arg#-out=}}"; done
exit 0"""
# This interpreter, wherever python3 resolves to something else (Windows' Store alias).
_PYTHON3 = f'exec "{Path(sys.executable).as_posix()}" "$@"'
_TERRAFORM = """case "$1" in
  show) [[ "$2" == "-json" ]] && echo '{"resource_changes": []}' || echo "plan text" ;;
esac"""


def _plan_step(tmp_path: Path, destroy: str, **extra: str) -> tuple[int, dict[str, str], str]:
    env = {
        "DESTROY": destroy, "STAGE": "x", "TF_VAR_alert_email": "a@b.c",
        "GITHUB_WORKSPACE": str(REPO), "RG": "rg-spa-dev-uks", "SUBSCRIPTION": "s1", **extra,
    }  # fmt: skip
    stubs = {"tf_stub": _TF, "terraform": _TERRAFORM, "python3": _PYTHON3}
    return _run(_PLAN.replace("scripts/terraform.sh", "tf_stub"), tmp_path, env, stubs)


@needs_bash
@pytest.mark.parametrize("destroy", ["true", "false"])
def test_a_plan_is_guarded_and_a_destroy_drops_the_admin_first(
    tmp_path: Path, destroy: str
) -> None:
    code, outputs, shown = _plan_step(tmp_path, destroy)
    assert code == 0, shown
    # Windows paths get a backslash.
    assert re.fullmatch("[0-9a-f]{64}", outputs["hash"].lstrip("\\"))
    calls = (tmp_path / "calls").read_text(encoding="utf-8").splitlines()
    assert "The plan holds" in shown
    if destroy == "true":
        removed = calls.index(f"platform state rm {_ADMIN}")
        assert calls.index("platform output -json") < removed  # the target, checked first
        assert "-destroy" in calls[removed + 1]
    else:
        assert all("state" not in c and "output" not in c for c in calls)
        assert "-destroy" not in calls[0]


@needs_bash
@pytest.mark.parametrize(
    "extra",
    [
        {"STATE_RG": "rg-other"},
        {"ADMIN_ID": _ADMIN_ID.replace("rg-spa-dev-uks", "rg-other")},
    ],
    ids=["state of another group", "admin of another group"],
)
def test_a_teardown_outside_its_group_destroys_nothing(
    tmp_path: Path, extra: dict[str, str]
) -> None:
    code, _, shown = _plan_step(tmp_path, "true", **extra)
    assert code == 1 and "nothing destroyed" in shown
    calls = (tmp_path / "calls").read_text(encoding="utf-8").splitlines()
    assert not any(c.startswith("platform state rm") or "-destroy" in c for c in calls)


def test_teardown_verifies_its_group_is_left_empty() -> None:
    residuals = TEARDOWN["residuals"]
    assert residuals["needs"] == "destroy" and "!cancelled()" in residuals["if"]
    run = residuals["steps"][-1]["run"]
    assert "az resource list" in run and "left in" in run


# --- smoke: a cold start is waited out, for liveness and for readiness ------------------------

_SMOKE = DEPLOY["smoke"]["steps"][0]["run"]
# Health answers at once; readiness fails twice (the first database connection), then holds.
_CURL = """url="${@: -1}"
case "$url" in
  */health) echo 200 ;;
  */ready) n=$(cat "$RUNNER_TEMP/ready" 2>/dev/null || echo 0)
    echo $((n + 1)) > "$RUNNER_TEMP/ready"
    (( n < 2 )) && echo 503 || echo 200 ;;
  */api/v1/me) echo 401 ;;
esac"""


@needs_bash
def test_the_smoke_test_waits_for_readiness_after_a_cold_start(tmp_path: Path) -> None:
    stubs = {"curl": _CURL, "sleep": "exit 0"}
    code, _, shown = _run(_SMOKE, tmp_path, {"URL": "https://api.example"}, stubs)
    assert code == 0, shown
    assert "sign-in enforced" in shown


@needs_bash
def test_the_smoke_test_still_fails_when_never_ready(tmp_path: Path) -> None:
    never = _CURL.replace("(( n < 2 ))", "(( n < 1000 ))")
    code, _, shown = _run(
        _SMOKE, tmp_path, {"URL": "https://api.example"}, {"curl": never, "sleep": "exit 0"}
    )
    assert code == 1 and "Not ready" in shown


# --- hosted-run seed: the owner's IDs come only from secrets and are never shown -------------

_SEED = _load(WORKFLOWS / "hosted-run.yml")["jobs"]["seed"]
_SEED_RUN = _step(_SEED["steps"], "name", "The test tenant and its admin member")["run"]
_SEED_ENV = {
    "HOSTED": '{"hosted_target": {"fqdn": "psql.example", "database": "spa"}}',
    "AZURE_CLIENT_ID": "client",
    "AZURE_TENANT_ID": "tenant",
}
_SEED_OID = "11111111-1111-4111-8111-111111111111"


def test_the_seed_runs_as_the_migrator_with_ids_only_from_secrets() -> None:
    assert _SEED["environment"] == "dev-migrate"
    env = _step(_SEED["steps"], "name", "The test tenant and its admin member")["env"]
    assert env["SPA_SEED_OID"] == "${{ secrets.SPA_SEED_OID }}"
    assert env["SPA_SEED_TID"] == "${{ secrets.SPA_SEED_TID }}"
    assert env["SPA_SEED_OID_2"] == "${{ secrets.SPA_SEED_OID_2 }}"  # the second analyst


@needs_bash
def test_the_seed_refuses_without_the_member_ids(tmp_path: Path) -> None:
    env = {**_SEED_ENV, "SPA_SEED_OID": "", "SPA_SEED_TID": ""}
    code, _, shown = _run(_SEED_RUN, tmp_path, env, {"uv": "exit 9"})
    assert code == 1 and "Set SPA_SEED_OID" in shown


@needs_bash
def test_the_seed_runs_the_module_and_never_shows_the_ids(tmp_path: Path) -> None:
    env = {**_SEED_ENV, "SPA_SEED_OID": _SEED_OID, "SPA_SEED_TID": _SEED_OID}
    uv = 'echo "$*" > "$RUNNER_TEMP/uv-args"; echo "Test member ready"'
    code, _, shown = _run(_SEED_RUN, tmp_path, env, {"uv": uv})
    assert code == 0, shown
    called = (tmp_path / "uv-args").read_text(encoding="utf-8").split()
    assert called == ["run", "--no-sync", "python", "-m", "scripts.hosted.seed_member"]
    assert _SEED_OID not in shown


# --- hosted-run agent-check: once, on the authorized image, keeping only its result line ------


def test_agent_check_runs_once_on_the_authorized_image_through_its_script() -> None:
    job = _HOSTED["jobs"]["agent-check"]
    assert job["if"] == "inputs.mode == 'agent-check'" and _needs(job) == ["target"]
    assert job["environment"] == "dev-infra" and "seed" not in _needs(job)
    step = _step(job["steps"], "name", "The agent-check job, once")
    assert step["env"]["DIGEST"] == "${{ inputs.image_digest }}"
    assert step["env"]["ATTEMPT"] == "${{ github.run_attempt }}"
    assert "scripts/hosted/agent-check-run.sh" in step["run"]
    assert "--command" not in step["run"] and "--args" not in step["run"]  # no overrides


# --- hosted-run campaign: seeded first, then the fixed job, as the deployer ---------------------

_HOSTED = _load(WORKFLOWS / "hosted-run.yml")
_CAMPAIGN = _HOSTED["jobs"]["campaign"]


def test_the_campaign_seeds_first_then_runs_the_fixed_job() -> None:
    modes = (_HOSTED.get("on") or _HOSTED[True])["workflow_dispatch"]["inputs"]["mode"]["options"]
    assert modes == ["seed", "campaign", "agent-check", "denials"]
    assert "campaign" in _HOSTED["jobs"]["seed"]["if"]
    assert {"seed", "target"} <= set(_needs(_CAMPAIGN)) and _CAMPAIGN[
        "if"
    ] == "inputs.mode == 'campaign'"
    assert _CAMPAIGN["environment"] == "dev-infra"
    run = _step(_CAMPAIGN["steps"], "name", "The campaign job, once")["run"]
    assert 'scripts/window/run-job.sh "$RG" "$JOB" 3900' in run
    assert "--command" not in run and "--args" not in run  # never overridden


_LOG = REPO / "scripts" / "hosted" / "campaign-log.sh"
_LA = """case "$1 $2 $3" in
  "config set extension.use_dynamic_install=yes_without_prompt"*) exit 0 ;;
  "resource list "*) echo log-spa-dev ;;
  "monitor log-analytics workspace") echo customer ;;
  "monitor log-analytics query") cat "$RUNNER_TEMP/rows.json" ;;
  *) echo "unexpected az $*" >&2; exit 9 ;;
esac"""


@needs_bash
def test_the_campaign_log_is_masked_but_keeps_the_campaign_tenants(tmp_path: Path) -> None:
    lines = [
        "campaign.tenant tenant=00000000-0000-4000-8000-00000000a9a9",
        "duplicates.run manifest=11111111-2222-4333-8444-555555555555 lock_ms=12",
        "contact someone@example.com",
        "campaign.finished status=0",
    ]
    (tmp_path / "rows.json").write_text(json.dumps([{"Log_s": line} for line in lines]))
    out = tmp_path / "campaign.log"
    script = f'bash "{_LOG.as_posix()}" rg exec-1 "{out.as_posix()}"'
    code, _, shown = _run(script, tmp_path, {}, {"az": _LA, "sleep": "exit 0"})
    assert code == 0, shown
    assert out.read_text().splitlines() == [
        "campaign.tenant tenant=00000000-0000-4000-8000-00000000a9a9",
        "duplicates.run manifest=<id> lock_ms=12",
        "contact <address>",
        "campaign.finished status=0",
    ]


@needs_bash
def test_a_log_without_its_last_line_fails_and_an_odd_execution_is_refused(tmp_path: Path) -> None:
    (tmp_path / "rows.json").write_text(json.dumps([{"Log_s": "campaign.tenant"}]))
    out = (tmp_path / "campaign.log").as_posix()
    # No wait: the last line never arrives.
    code, _, shown = _run(
        f'SPA_LOG_WAIT_SECONDS=0 bash "{_LOG.as_posix()}" rg exec-1 "{out}"',
        tmp_path, {}, {"az": _LA, "sleep": "exit 0"},
    )  # fmt: skip
    assert code == 1 and "hasn't arrived" in shown
    code, _, _ = _run(f'bash "{_LOG.as_posix()}" rg "x; rm" "{out}"', tmp_path, {}, {"az": _LA})
    assert code == 1


def test_the_campaign_refuses_to_overlap_an_earlier_execution_and_keeps_its_log() -> None:
    run = _step(_CAMPAIGN["steps"], "name", "The campaign job, once")["run"]
    assert "An earlier campaign execution hasn't ended" in run
    assert run.index("job execution list") < run.index("run-job.sh")
    log = _step(_CAMPAIGN["steps"], "name", "The execution's log, sanitized")
    assert "campaign-log.sh" in log["run"] and "!cancelled()" in log["if"]


# --- hosted-run denials: each GitHub identity refuses a job its trust doesn't name ------------

_OIDC = REPO / "scripts" / "hosted" / "oidc-denials.sh"
_IDENTITIES = ("CHECKPOINT", "COST", "DEPLOY", "MIGRATE", "PLAN", "REAPER")
_CLIENTS = {f"AZURE_CLIENT_ID_{n}": f"client-{n.lower()}-0000" for n in _IDENTITIES}
_SUBJECT = "repo:o/r:environment:dev-plan"
_ASSERTION = "e30." + base64.urlsafe_b64encode(json.dumps({"sub": _SUBJECT}).encode()).decode()
# GitHub's token endpoint answers the assertion; Entra answers each exchange by client ID:
# a token for the clients in $ACCEPT, otherwise a refusal with code $REFUSAL (or 700213).
_ENTRA = f"""out=""; client=""; prev=""
for a in "$@"; do
  [[ "$prev" == "-o" ]] && out="$a"
  [[ "$a" == client_id=* ]] && client="${{a#client_id=}}"
  prev="$a"
done
if [[ "$*" == *AzureADTokenExchange* ]]; then
  echo '{{"value": "{_ASSERTION.rstrip("=")}.sig"}}'; exit 0
fi
case " $ACCEPT " in
  *" $client "*) echo '{{"access_token": "SECRET-TOKEN"}}' > "$out"; printf 200 ;;
  *) echo "{{\\"error_codes\\": [${{REFUSAL:-700213}}]}}" > "$out"; printf 400 ;;
esac"""
_OIDC_ENV = {
    **_CLIENTS,
    "ACTIONS_ID_TOKEN_REQUEST_URL": "https://token.example/?v=1",
    "ACTIONS_ID_TOKEN_REQUEST_TOKEN": "request-token",
}


def _denials(tmp_path: Path, trusted: str, **env: str) -> tuple[int, str]:
    script = f'bash "{_OIDC.as_posix()}" directory {trusted}'
    code, _, shown = _run(script, tmp_path, {**_OIDC_ENV, **env}, {"curl": _ENTRA})
    return code, shown


@needs_bash
def test_the_trusted_identity_signs_in_and_every_other_is_refused(tmp_path: Path) -> None:
    code, shown = _denials(tmp_path, "PLAN", ACCEPT="client-plan-0000")
    assert code == 0, shown
    assert f"Subject: {_SUBJECT}" in shown
    assert "PLAN: accepted" in shown
    for name in set(_IDENTITIES) - {"PLAN"}:
        assert f"{name}: refused AADSTS700213" in shown
    assert "SECRET-TOKEN" not in shown and not any(c in shown for c in _CLIENTS.values())


@needs_bash
@pytest.mark.parametrize(
    ("trusted", "accept", "refusal"),
    [
        ("none", "client-deploy-0000", "700213"),  # an untrusted job signed in
        ("PLAN", "", "700213"),  # the trusted one was refused: the request is wrong
        ("none", "", "7000215"),  # refused, but not for the subject
    ],
)
def test_any_other_outcome_fails_the_check(
    tmp_path: Path, trusted: str, accept: str, refusal: str
) -> None:
    code, shown = _denials(tmp_path, trusted, ACCEPT=accept, REFUSAL=refusal)
    assert code == 1, shown
    assert "SECRET-TOKEN" not in shown


@needs_bash
def test_the_check_refuses_a_missing_identity(tmp_path: Path) -> None:
    code, shown = _denials(tmp_path, "none", AZURE_CLIENT_ID_COST="")
    assert code == 1 and "COST" in shown


_JOBS = _HOSTED["jobs"]


def test_the_denials_run_from_no_environment_and_from_the_plans_with_every_identity() -> None:
    modes = (_HOSTED.get("on") or _HOSTED[True])["workflow_dispatch"]["inputs"]["mode"]["options"]
    assert "denials" in modes
    for job, environment, trusted in (
        ("oidc-untrusted", None, "none"),
        ("oidc-plan", "dev-plan", "PLAN"),
    ):
        spec = _JOBS[job]
        assert spec["if"] == "inputs.mode == 'denials'" and spec.get("environment") == environment
        step = _step(spec["steps"], "name", "Each identity's sign-in")
        assert step["run"].strip() == (
            f'scripts/hosted/oidc-denials.sh "$AZURE_TENANT_ID" {trusted}'
        )
        assert {k: v for k, v in step["env"].items() if k in _CLIENTS} == {
            k: f"${{{{ vars.{k} }}}}" for k in _CLIENTS
        }
        assert not any(str(s.get("uses", "")).startswith("azure/login@") for s in spec["steps"])


def test_another_tenants_case_is_read_as_the_migrator() -> None:
    spec = _JOBS["foreign-case"]
    assert spec["if"] == "inputs.mode == 'denials'" and spec["environment"] == "dev-migrate"
    assert "target" in _needs(spec)
    run = _step(spec["steps"], "name", "One case of the second tenant")["run"]
    assert "scripts/window/db.sh migrator" in run
    assert "python -m scripts.hosted.foreign_case" in run


_CI = _load(WORKFLOWS / "ci.yml")["jobs"]


def test_the_review_ui_job_gates_publish_and_the_required_check() -> None:
    # The review screens' real-API browser suite must pass before an image is published.
    assert "review-ui" in _CI
    for job in ("publish", "ci-gate"):
        assert "review-ui" in _CI[job]["needs"]
    gate = _CI["ci-gate"]["steps"][0]["run"]
    assert f"length == {len(_CI['ci-gate']['needs'])}" in gate


def test_the_review_ui_job_runs_the_browser_suite_on_a_disposable_cluster() -> None:
    job = _CI["review-ui"]
    runs = "\n".join(step.get("run", "") for step in job["steps"])
    for command in ("npm run build:e2e", "npm run build:nocfg", "playwright.review.config.ts"):
        assert command in runs
    assert "pytest" not in runs
    tests = _step(job["steps"], "name", "Review UI browser tests (real API, disposable cluster)")
    assert tests["env"]["SPA_TEST_CLUSTER_DISPOSABLE"] == "1"


def test_the_product_bundle_carries_no_test_harness() -> None:
    runs = [step.get("run", "") for step in _CI["web"]["steps"]]
    assert "! grep -rq -e '__e2e' -e 'e2e-harness' dist" in runs


def test_the_smoke_test_proves_the_image_has_no_test_code_or_routes() -> None:
    smoke = (REPO / "scripts" / "ci" / "smoke.sh").read_text(encoding="utf-8")
    assert "docker run --rm --entrypoint sh spa-api:local -c '! test -e tests'" in smoke
    assert '[ "$(code /__e2e/token)" = 404 ]' in smoke


# --- ledger snapshots: gh-cost only, off until enabled ----------------------------------------


def test_the_ledger_snapshot_runs_as_gh_cost_only_once_enabled() -> None:
    workflow = _load(WORKFLOWS / "ledger-snapshot.yml")
    [job] = workflow["jobs"].values()
    assert workflow["permissions"] == {}
    assert job["if"] == "vars.LEDGER_SNAPSHOTS == 'enabled'"  # off until the owner enables it
    assert (job["environment"], job["permissions"]) == (
        "dev-cost",
        {"contents": "read", "id-token": "write"},
    )
    [run] = [step for step in job["steps"] if "run" in step]
    assert run["run"] == "uv run --no-sync python -m spa.ledger snapshot"  # nothing else
    env = run["env"]
    assert env["SPA_LEDGER_AUTH"] == "entra-oidc"
    assert env["SPA_LEDGER_AZURE_CLIENT_ID"] == "${{ vars.AZURE_CLIENT_ID_COST }}"
    assert "secrets." not in str(job)
