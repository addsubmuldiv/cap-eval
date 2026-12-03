#!/bin/bash
set -eu

if python3 -I "$(dirname "$0")/check.py" /app/output/totals.tsv; then
    reward=1
else
    status=$?
    if [ "$status" -ne 3 ]; then
        exit "$status"
    fi
    reward=0
fi
printf '%s\n' "$reward" > /logs/verifier/reward.txt
