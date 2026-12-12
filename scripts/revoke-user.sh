#!/usr/bin/env bash
# Revoke a user's DB Ops sessions: same upsert as dbops_core.revocations.revoke. Use it when someone was
# disabled directly in the AWS console (the Users page does this itself). Sessions are rejected from 2 s on.
#   DATABASE_URL=postgresql://... scripts/revoke-user.sh <username>
set -euo pipefail

if [ "$#" -ne 1 ]; then
  echo "usage: DATABASE_URL=<postgres url> $0 <username>" >&2
  exit 2
fi
username="$1"

if ! [[ "$username" =~ ^[a-z0-9][a-z0-9._-]{2,31}$ ]]; then
  echo "invalid username: use 3-32 characters from a-z, 0-9, '.', '_' or '-'" >&2
  exit 1
fi
: "${DATABASE_URL:?set DATABASE_URL to the DB Ops database}"

# the username goes in as a psql variable, never into the SQL text
psql "$DATABASE_URL" -v ON_ERROR_STOP=1 -v username="$username" <<'SQL'
INSERT INTO auth_revocations (username, revoked_at, reason)
VALUES (:'username', now() + interval '2 seconds', 'manual')
ON CONFLICT (username) DO UPDATE SET revoked_at = EXCLUDED.revoked_at, reason = EXCLUDED.reason;
SQL
echo "revoked sessions of $username"
