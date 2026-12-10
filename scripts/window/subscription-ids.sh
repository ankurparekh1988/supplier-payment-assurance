#!/usr/bin/env bash
# Resource IDs hold the subscription ID, a secret, and Actions drops any job output that holds a
# secret. So they leave a job with a placeholder in its place and get it back where they're used.
# Usage: scripts/window/subscription-ids.sh <hide|restore>   (stdin to stdout)
# Needs AZURE_SUBSCRIPTION_ID.
set -euo pipefail

subscription="${AZURE_SUBSCRIPTION_ID:-}"
hex="[0-9A-Fa-f]"
if [[ ! "$subscription" =~ ^$hex{8}-$hex{4}-$hex{4}-$hex{4}-$hex{12}$ ]]; then
  echo "AZURE_SUBSCRIPTION_ID isn't a subscription ID." >&2
  exit 2
fi
placeholder="<subscription>"

case "${1:-}" in
  hide) sed "s/$subscription/$placeholder/gI" ;;
  # Lower case, as every comparison of resource IDs here is.
  restore) sed "s/$placeholder/${subscription,,}/g" ;;
  *) echo "Usage: scripts/window/subscription-ids.sh <hide|restore>" >&2; exit 2 ;;
esac
