#!/usr/bin/env bash
# One-time: create the first PRIVILEGED admin in the Cognito user pool. Cognito emails the invitation
# (temporary password); the admin sets a password and enrolls TOTP MFA at first sign-in.
#   COGNITO_USER_POOL_ID=eu-west-1_xxxx scripts/bootstrap-admin.sh <username> <email>
set -euo pipefail

if [ "$#" -ne 2 ]; then
  echo "usage: COGNITO_USER_POOL_ID=<pool id> $0 <username> <email>" >&2
  exit 2
fi
username="$1"
email="$2"

if ! [[ "$username" =~ ^[a-z0-9._-]{3,32}$ ]]; then
  echo "invalid username: use 3-32 characters from a-z, 0-9, '.', '_' or '-'" >&2
  exit 1
fi
: "${COGNITO_USER_POOL_ID:?set COGNITO_USER_POOL_ID to the user pool id}"

aws cognito-idp admin-create-user \
  --user-pool-id "$COGNITO_USER_POOL_ID" \
  --username "$username" \
  --user-attributes Name=email,Value="$email" Name=email_verified,Value=true \
  --desired-delivery-mediums EMAIL
aws cognito-idp admin-add-user-to-group \
  --user-pool-id "$COGNITO_USER_POOL_ID" \
  --username "$username" \
  --group-name PRIVILEGED
echo "created $username in PRIVILEGED; an invitation was emailed to $email"
