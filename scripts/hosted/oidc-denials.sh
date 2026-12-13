#!/usr/bin/env bash
# Exchanges this job's GitHub OIDC token at Entra as each GitHub identity, as Azure login
# does. The trusted one must sign in, which shows the request itself is sound; every other
# must be refused with AADSTS700213 (no federated credential matches this job's subject).
# Identities come from the AZURE_CLIENT_ID_<NAME> variables. Prints the job's subject and
# each name's outcome, never a token or a client ID.
# Usage: scripts/hosted/oidc-denials.sh <directory ID> <trusted NAME, or none>
set -euo pipefail

directory="$1"
trusted="$2"
names=(CHECKPOINT COST DEPLOY MIGRATE PLAN REAPER)

assertion="$(curl -fsS -H "Authorization: bearer $ACTIONS_ID_TOKEN_REQUEST_TOKEN" \
  "$ACTIONS_ID_TOKEN_REQUEST_URL&audience=api://AzureADTokenExchange" | jq -r '.value')"
[[ -n "$assertion" && "$assertion" != null ]] || { echo "::error::No GitHub token"; exit 1; }
echo "::add-mask::$assertion"
payload="$(cut -d. -f2 <<< "$assertion" | tr '_-' '/+')"
while (( ${#payload} % 4 )); do payload+="="; done
echo "Subject: $(base64 -d <<< "$payload" | jq -r '.sub')"

body="$(mktemp)"
trap 'rm -f "$body"' EXIT
failed=0
for name in "${names[@]}"; do
  var="AZURE_CLIENT_ID_$name"
  client="${!var:-}"
  [[ -n "$client" ]] || { echo "::error::$name has no client ID"; exit 1; }
  # The body holds a token when the exchange succeeds: it stays in the file, never shown.
  status="$(curl -sS -o "$body" -w '%{http_code}' \
    "https://login.microsoftonline.com/$directory/oauth2/v2.0/token" \
    --data-urlencode "client_id=$client" \
    --data-urlencode "grant_type=client_credentials" \
    --data-urlencode "scope=https://management.azure.com/.default" \
    --data-urlencode "client_assertion_type=urn:ietf:params:oauth:client-assertion-type:jwt-bearer" \
    --data-urlencode "client_assertion=$assertion")"
  if [[ "$status" == 200 ]]; then
    got="accepted"
  else
    got="refused AADSTS$(jq -r '.error_codes[0] // "?"' "$body" 2> /dev/null || echo "?")"
  fi
  if [[ "$name" == "$trusted" ]]; then want="accepted"; else want="refused AADSTS700213"; fi
  echo "$name: $got"
  [[ "$got" == "$want" ]] || { echo "::error::$name: expected $want"; failed=1; }
  : > "$body"
done
exit "$failed"
