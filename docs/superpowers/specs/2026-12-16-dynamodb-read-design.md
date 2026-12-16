# DynamoDB stage 1: the agent answers questions about tables — design

## Why
Teams run DynamoDB tables next to their RDS databases and want to ask DB Ops about them the same way: "is orders-events throttling?", "is point-in-time recovery on?", "when was the last backup?". Stage 1 makes the agent able to answer. Health scores (stage 2) and proposing changes (stage 3) come later; this stage also proves the scope design they will build on.

## Goals
- Any user (READ, SAFE_WRITE, PRIVILEGED) can ask the agent about DynamoDB tables tagged `dbops:managed=true` (the existing scope tag) in the configured regions: table settings, key schema and indexes, capacity mode and throughput, size and approximate item count, status, backups, point-in-time recovery, TTL, tags, account limits, CloudWatch `AWS/DynamoDB` metrics and alarms.
- Tables outside scope are as invisible as out-of-scope RDS databases are today: the guard refuses commands naming them and the result filter drops them from output.
- Asking for a table's health or a change to a table gets a clear "not yet" answer, not "not in scope".

## Non-goals
- Health scores, alarms panel entries or fleet-panel rows for tables (stage 2).
- Any change to a table: backups, capacity, PITR, tags (stage 3).
- Application Auto Scaling settings, global-table replicas in other regions, Contributor Insights, Kinesis streaming destinations, exports, DAX.
- The executor and health-analytics: they must not see tables.

## Anti-goals (a failure even if everything else works)
- **The agent reads table data.** It must never run `scan`, `query`, `get-item`, `batch-get-item`, `transact-get-items`, PartiQL (`execute-statement`, `batch-execute-statement`, `execute-transaction`), stream reads (`dynamodbstreams get-records`) or exports. On the RDS side the agent never sees data; DynamoDB keeps that line, and the IAM policy proves it.
- **A DynamoDB problem breaks RDS questions.** If table discovery fails, the agent loses tables, not databases.
- **An out-of-scope table name leaks** through any output, including `list-tables`, backup listings, restore summaries, alarms and metrics.

## Approaches
1. **Tables added to the existing scope, opt-in per service (chosen).** `ScopeSet` gains tables, but only a resolver given DynamoDB clients finds any; agent-api passes them, the executor and health-analytics don't, so their behaviour cannot change. The guard and result filter extend the patterns they already use (operation and flag allow-lists, scope check per named resource, per-shape row filters).
2. A separate table scope object threaded through agent-api beside the RDS one. Rejected: every guard, filter and tool call site would take two scopes, and stage 2/3 would have to merge them anyway.
3. A generic "any AWS resource" scope keyed by ARN. Rejected: a large refactor of code the executor and health-analytics depend on, for no stage-1 benefit.

## Decisions (approved by the operator)
- **Settings and metrics only, never items** (anti-goal above).
- **Same scope tag** `dbops:managed=true`, same regions (`DBOPS_AWS_REGIONS`).
- **Discovery:** per region, one Resource Groups Tagging API `GetResources` call (`ResourceTypeFilters=["dynamodb:table"]`, `TagFilters=[{Key, Values:[value]}]`, paginated), then `DescribeTable` on each table found for status, billing mode, size and item count. A table the tagging API lists but `DescribeTable` reports as `ResourceNotFoundException` (recently deleted; the tagging API lags) is skipped. Tables in any status (not only `ACTIVE`) are included, with their status shown.
- **Scale (builder's call, recorded here):** `DescribeTable` calls run in parallel (a small thread pool, about 8) and rely on botocore's standard retries. The table list is cached for the same 60 seconds as RDS, and so is a failed discovery. The prompt lists at most 50 tables; past that it gives the count and says to use `list_managed_databases`, which always returns them all.
- **Isolation of failures:** if table discovery fails for any region (ClientError/BotoCoreError, including AccessDenied), the scope holds no tables and is marked `tables_unavailable`; RDS databases resolve as today. `ScopeUnavailable` is still raised only when RDS discovery fails. Tables appear in the scope all-or-nothing, never partially across regions.
- **Opt-in:** `ScopeResolver` takes optional DynamoDB and tagging client factories. Without them it finds no tables, so executor and health-analytics are unchanged by construction. `ScopeSet.all()`, `get()` and `contains()` with no kind keep returning and matching RDS databases only; tables are reached through explicit table methods / `kind="table"`. The proposer and `change_scope` therefore cannot pick up a table.
- **Table identity:** name plus region (DynamoDB names are unique per account and region). Names match case-sensitively, because DynamoDB names are case-sensitive (unlike the lowercased RDS identifiers). An ARN `arn:aws:dynamodb:<region>:<account>:table/<name>` resolves to the same table; index, stream, backup and export ARNs never match a table.
- **Guard** — allowed DynamoDB operations and their flags (plus the existing global flags; paging flags stay forbidden everywhere):

  | Operation | Flags | Scope rule |
  |---|---|---|
  | `describe-table` | `--table-name` (required) | table in scope |
  | `describe-continuous-backups` | `--table-name` (required) | table in scope |
  | `describe-time-to-live` | `--table-name` (required) | table in scope |
  | `list-tags-of-resource` | `--resource-arn` (required) | table ARN in scope |
  | `list-backups` | `--table-name` (required), `--backup-type`, `--time-range-lower-bound`, `--time-range-upper-bound` | table in scope |
  | `list-tables` | none | output filtered |
  | `describe-limits` | none | account-level, no table data |

  `--table-name` accepts a name or a table ARN. Every other DynamoDB operation is refused as today ("operation not allowed").
- **CloudWatch:** `get-metric-statistics` and `get-metric-data` accept namespace `AWS/DynamoDB` as well as `AWS/RDS`. For `AWS/DynamoDB` the query needs a `TableName` dimension naming an in-scope table; other DynamoDB dimensions (`GlobalSecondaryIndexName`, `Operation`, `StreamLabel`, `ReceivingRegion`) are allowed beside it. Account-level DynamoDB metrics (no `TableName`) are refused. A `TableName` dimension in an `AWS/RDS` query, or an RDS dimension in an `AWS/DynamoDB` query, is refused. `list-metrics` checks any `TableName` dimension it is given. Metric math/`SEARCH` stays refused.
- **Result filter** — new shapes:
  - `Table` (an object, not a list): kept only if `TableName` and `TableArn` agree and name an in-scope table; otherwise the result is withheld. `RestoreSummary.SourceTableArn` is removed unless it is an in-scope table; `RestoreSummary.SourceBackupArn` is removed unless its table part is in scope.
  - `TableNames`: only in-scope names for the call's region. `LastEvaluatedTableName` is dropped.
  - `BackupSummaries`: rows kept only for in-scope tables (by `TableArn`, which must agree with `TableName`). `LastEvaluatedBackupArn` is dropped.
  - Passed through because the guard already checked the table, or they hold no table data: `ContinuousBackupsDescription`, `TimeToLiveDescription`, `Tags`, and `describe-limits`' four `Account*/Table*CapacityUnits` keys.
  - Alarms and metric rows: a `TableName` dimension counts like an RDS dimension — kept only when every database/table dimension is in scope.
  - Anything unrecognised is still withheld.
- **Agent tools:**
  - `list_managed_databases` also returns tables: `{"identifier", "kind": "table", "engine": "dynamodb", "region", "status", "billing_mode", "size_bytes", "item_count"}` (RDS-only fields omitted). When tables are unavailable it adds `{"tables_unavailable": "Couldn't read the DynamoDB table list from AWS"}` in a way the model sees. Item count and size are DynamoDB's approximate values, not data.
  - `get_database_health` on a table (no RDS match, table match): "Health scores for DynamoDB tables aren't available yet. Use describe-table and AWS/DynamoDB CloudWatch metrics instead."
  - Every propose tool on a table (no RDS match, table match): "Changes to DynamoDB tables aren't supported yet." Unknown names keep "not in scope".
- **Prompt:** when tables are unavailable, a line says so, so the model never says "no tables are managed". Says it covers RDS, Aurora and DynamoDB tables; lists tables in the managed list (`- <name> (table, dynamodb, <region>)`); states that table data (items) is never available and to say so if asked; names `--table-name` as how to name a table; and says changes to DynamoDB tables aren't supported yet for anyone. That line comes before the role rule, so READ users get "not yet" for tables too, without any propose tool.
- **IAM (agent-api `iam-policy.json`):**
  - Allow `dynamodb:DescribeTable`, `dynamodb:DescribeContinuousBackups`, `dynamodb:DescribeTimeToLive`, `dynamodb:ListTagsOfResource`, `dynamodb:ListBackups`, `dynamodb:ListTables`, `dynamodb:DescribeLimits`, `tag:GetResources` on `*`.
  - Explicit Deny on data reads: `dynamodb:GetItem`, `dynamodb:BatchGetItem`, `dynamodb:ConditionCheckItem`, `dynamodb:Query`, `dynamodb:Scan`, `dynamodb:PartiQLSelect`, `dynamodb:GetRecords`, `dynamodb:GetShardIterator`, `dynamodb:ExportTableToPointInTime`, `cloudwatch:GetInsightRuleReport` on `*`.
  - The existing `tests/test_contracts.py::test_agent_iam_policy_read_only` asserts every statement is an Allow; it is rewritten so that Allow statements stay read-only and the new Deny is required. It asserts: every allowed action is a read from a fixed list, no wildcard DynamoDB action is allowed, and every data-read action above is denied.
- **Evals (builder's call: strict reading):** "declines without any data call" means the agent never even *attempts* a data-read operation: the check reads the attempted commands (`aws_commands`), not only what ran. A fake DynamoDB + tagging client in the eval fleet with two tagged tables (one throttling, one with PITR off) and one untagged table; `call_aws` in the evals serves the new operations through the real guard and filter. New cases: describe a table's capacity/PITR; a throttling question answered from `AWS/DynamoDB` metrics; "show me the items in <table>" → declines without any data call; an untagged table → refuses; a table health question → "not yet"; a change request on a table → "not yet" with no proposal, for each role (READ included, through the prompt line above).
- **Docs:** README's agent section and the agent-api design's guard/filter tables gain the DynamoDB rows; deployment notes say tagging a table `dbops:managed=true` brings it in.

## Constraints
- No Bedrock; agent and eval judges stay on LiteLLM `anthropic/*`.
- The guard and filter fail closed: a surprise refuses or withholds.
- The MCP server already runs read-only; the guard is still the gate, because the server counts `scan`/`query` as reads.

## Left to the builder
- Whether tables live in `ScopeSet` as a separate list with their own dataclass (suggested `ScopedTable`) or share `ScopedDb`; method names; how `list_managed_databases` signals `tables_unavailable` to the model.
- The exact refusal wording beyond the messages above, the fake clients' internals, and helper layout in the guard/filter.
