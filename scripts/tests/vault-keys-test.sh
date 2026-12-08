#!/usr/bin/env bash
# Tests scripts/window/vault-keys.sh against a stubbed az: EXISTS (secret present), VERSIONS
# (its version count) and VALUE (its value) describe the vault.
# Usage: bash scripts/tests/vault-keys-test.sh
set -uo pipefail

repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
failures=0
stubs="$(mktemp -d)"
trap 'rm -rf "$stubs"' EXIT
cat > "$stubs/az" <<'STUB'
#!/usr/bin/env bash
case "$*" in
  *"secret list "*) echo "${EXISTS:-1}" ;;
  *"list-versions"*) echo "${VERSIONS:-1}" ;;
  *"secret show"*) echo "${VALUE:-k1}" ;;
esac
exit 0
STUB
chmod +x "$stubs/az"

expect() {
  local want="$1" description="$2" mode="$3"
  shift 3
  env "$@" PATH="$stubs:$PATH" SPA_PSEUDONYM_KEY=k1 SPA_ENVELOPE_KEY=k1 \
    bash "$repo_root/scripts/window/vault-keys.sh" kv "$mode" >/dev/null 2>&1
  local got=$?
  if [[ "$got" == "$want" ]]; then
    echo "ok   $description"
  else
    echo "FAIL $description: exit $got, expected $want"
    failures=$((failures + 1))
  fi
}

expect 0 "the same single version passes"          check  EXISTS=1 VERSIONS=1 VALUE=k1
expect 1 "a second version is a rotation"          check  EXISTS=1 VERSIONS=2 VALUE=k1
expect 1 "a different value is refused"            check  EXISTS=1 VERSIONS=1 VALUE=k2
expect 1 "a missing key fails a check"             check  EXISTS=0
expect 0 "a missing key is set once on the first open" ensure EXISTS=0
expect 1 "ensure never overwrites a different key" ensure EXISTS=1 VERSIONS=1 VALUE=k2

if (( failures )); then
  echo "$failures failure(s)"
  exit 1
fi
echo "all passed"
