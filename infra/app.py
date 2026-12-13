#!/usr/bin/env python3
"""DB Ops CDK app. Run by the CDK CLI (see cdk.json); `python app.py --skip-network-checks` skips the route checks,
as does `cdk synth -c skipNetworkChecks=true`.

Context: copy cdk.context.example.json to cdk.context.json and fill in real values (the CLI also caches the VPC
lookup there), or pass each value with `-c key=value`. Every key is parsed in dbops_infra/context.py.
"""

from dbops_infra.main import main

if __name__ == "__main__":
    main()
