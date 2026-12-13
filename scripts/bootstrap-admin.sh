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

if ! [[ "$username" =~ ^[a-z0-9][a-z0-9._-]{2,31}$ ]]; then
  echo "invalid username: use 3-32 characters from a-z, 0-9, '.', '_' or '-'" >&2
  exit 1
fi
: "${COGNITO_USER_POOL_ID:?set COGNITO_USER_POOL_ID to the user pool id}"

# idempotent: a user left over from a failed earlier run is reused, not re-created
if aws cognito-idp admin-get-user --user-pool-id "$COGNITO_USER_POOL_ID" --username "$username" >/dev/null 2>&1; then
  echo "user $username already exists; skipping creation"
else
  aws cognito-idp admin-create-user \
    --user-pool-id "$COGNITO_USER_POOL_ID" \
    --username "$username" \
    --user-attributes Name=email,Value="$email" Name=email_verified,Value=true \
    --desired-delivery-mediums EMAIL
fi
if ! aws cognito-idp admin-add-user-to-group \
  --user-pool-id "$COGNITO_USER_POOL_ID" \
  --username "$username" \
  --group-name PRIVILEGED; then
  {
    echo "user $username exists but is NOT in PRIVILEGED (does the group exist?). After fixing, run:"
    echo "  aws cognito-idp admin-add-user-to-group --user-pool-id $COGNITO_USER_POOL_ID --username $username --group-name PRIVILEGED"
  } >&2
  exit 1
fi
echo "$username is in PRIVILEGED; an invitation was emailed to $email if the user was new"
