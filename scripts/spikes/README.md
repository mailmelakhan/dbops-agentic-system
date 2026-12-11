# Spikes

Throwaway real-AWS checks for the executor (spec section 13). Not part of the product or CI.

`spike_rds.py` uses the `default` AWS profile in `us-east-1` and creates small RDS resources tagged
`dbops:spike=true` (a db.t4g.micro Postgres instance and a db.t4g.medium Aurora cluster). It costs a few dollars.

    uv run python scripts/spikes/spike_rds.py up             # create + snapshot; re-run if it times out
    uv run python scripts/spikes/spike_rds.py cancel-check
    uv run python scripts/spikes/spike_rds.py restore-check
    uv run python scripts/spikes/spike_rds.py events
    uv run python scripts/spikes/spike_rds.py iam-check      # iam simulate-custom-policy only
    uv run python scripts/spikes/spike_rds.py down           # delete everything tagged dbops:spike=true

Always finish with `down`; it prints `nothing left` when clean. Results are recorded in spec section 13.

## Health (part 4)

`spike_health.py` reuses `spike_rds.py up` (Postgres + Aurora) and turns Performance Insights on for the Postgres
instance. Extra resources are named `dbops-spike-*` (an alarm, an EventBridge rule, an SQS queue).
Results are recorded in the health-analytics spec section 15.

    uv run python scripts/spikes/spike_health.py up              # re-run if it times out
    uv run python scripts/spikes/spike_health.py anomaly         # ANOMALY_DETECTION_BAND alarm without PutAnomalyDetector
    uv run python scripts/spikes/spike_health.py events          # alarm state change -> EventBridge -> SQS, raw messages
    uv run python scripts/spikes/spike_health.py pi              # PI responses, enabled vs disabled
    uv run python scripts/spikes/spike_health.py params          # max_connections raw strings
    uv run python scripts/spikes/spike_health.py aurora-metrics  # which dimension each Aurora metric has
    uv run python scripts/spikes/spike_health.py down            # delete everything; must print `nothing left`

Anomaly alarms auto-create a CloudWatch anomaly detector that outlives its alarm. health-analytics never deletes
detectors (`cloudwatch:DeleteAnomalyDetector` cannot be scoped to `dbops-*`); an admin removes leftovers
(`spike_health.py down` removes the spike's own).
