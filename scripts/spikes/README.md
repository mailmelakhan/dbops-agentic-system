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
