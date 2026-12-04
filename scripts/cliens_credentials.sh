#!/usr/bin/env bash
# Short-lived AWS credentials for watching the live CLIENS site (SSM tunnel + its fixes).
#
# Uses only the limited `pmims` profile (IAM user pmims-deployer); the long-lived key never
# leaves ~/.aws. STS GetSessionToken returns credentials that expire on their own (12 h by
# default), so the containers never hold a permanent key. The file lives OUTSIDE the repo
# with mode 600, and no credential value is ever printed.
#
#   bash scripts/cliens_credentials.sh          # called by `make up` (and `make creds`)
set -euo pipefail

PROFILE="${CLIENS_AWS_PROFILE:-pmims}"
OUT="${CLIENS_AWS_ENV:-$HOME/.config/pmims/cliens-aws.env}"
HOURS="${CLIENS_SESSION_HOURS:-12}"

mkdir -p "$(dirname "$OUT")"
umask 077

# Read into variables (never echoed), then write the env file in one step.
read -r key_id secret token expires < <(
  aws sts get-session-token --profile "$PROFILE" --duration-seconds $((HOURS * 3600)) \
    --query 'Credentials.[AccessKeyId,SecretAccessKey,SessionToken,Expiration]' --output text
)
if [[ -z "${key_id:-}" || -z "${token:-}" ]]; then
  echo "could not get session credentials for profile '$PROFILE'" >&2
  exit 1
fi
printf 'AWS_ACCESS_KEY_ID=%s\nAWS_SECRET_ACCESS_KEY=%s\nAWS_SESSION_TOKEN=%s\n' \
  "$key_id" "$secret" "$token" > "$OUT.tmp"
mv "$OUT.tmp" "$OUT"
unset key_id secret token
echo "session credentials written to $OUT (valid until $expires; values not shown)"
