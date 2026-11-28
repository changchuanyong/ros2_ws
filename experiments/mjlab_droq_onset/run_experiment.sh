#!/usr/bin/env bash
set -eo pipefail
cd -- "$(dirname -- "$0")"
source "$HOME/miniforge3/etc/profile.d/conda.sh"
conda activate mjlab
set -u
export PYTHONPATH="$PWD/..:$PWD/../scripts"

for attempt in $(seq 1 30); do
    if test -s trace_exit; then
        break
    fi
    sleep 10
done
test "$(cat trace_exit)" = 0

python -B -u train_onset.py --output run --num-envs 64 --utd 1 \
    --steps 30056 --milestone 28200 30056 --resume "$PWD/../early_v2_64env/droq_26408.pt"
python -B -u ../eval_strict_checkpoint.py run/droq_30056.pt run/eval_30056.json

passed=$(python -B - <<'PY'
import json
from pathlib import Path

report = json.loads(Path("run/eval_30056.json").read_text())
episodes = [episode for score in report["scores"] for episode in score["episodes"]]
assert report["reload_equal"] and len(episodes) == 8
print(sum(episode["strict_score_gate"] for episode in episodes))
PY
)
printf 'ONSET_FINAL_GATE %s/8\n' "$passed"
if test "$passed" -ne 8; then
    python -B -u ../eval_strict_checkpoint.py run/droq_28200.pt run/eval_28200.json
fi
