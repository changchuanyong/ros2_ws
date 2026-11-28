"""Scaling sweep: full PPO training throughput vs num_envs (unified口径).

Runs scripts/train.py as a subprocess per env count (full memory release between
runs), parses rsl_rl Perf/total_fps steady state (skip first 3 warmup iters), and
writes logs/scaling_results.json. Aggregate policy-steps/s INCLUDES the PPO
learner, so it is directly comparable to the CPU full-training benchmark.

Run in conda mjlab on Jetson (nohup recommended):
  python -B scripts/sweep_scaling.py --iters 8
"""
import os
os.environ.setdefault("MUJOCO_GL", "egl")
os.environ.setdefault("CUDA_VISIBLE_DEVICES", "0")
import argparse
import glob
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PY = sys.executable


def steady_fps(logdir):
  from tensorboard.backend.event_processing.event_accumulator import EventAccumulator
  ds = sorted(glob.glob(str(Path(logdir) / "events*")))
  if not ds:
    return None
  ea = EventAccumulator(ds[-1], size_guidance={"scalars": 0})
  ea.Reload()
  tags = ea.Tags()["scalars"]
  if "Perf/total_fps" not in tags:
    return None
  fps = [x.value for x in ea.Scalars("Perf/total_fps")]
  ct = [x.value for x in ea.Scalars("Perf/collection_time")]
  lt = [x.value for x in ea.Scalars("Perf/learning_time")]
  s = slice(3, None) if len(fps) > 4 else slice(None)
  f, c, l = fps[s], ct[s], lt[s]
  mean = lambda a: sum(a) / len(a) if a else 0.0
  return {"iters_logged": len(fps), "total_fps": round(mean(f), 2),
          "collection_s": round(mean(c), 3), "learning_s": round(mean(l), 3)}


def main():
  ap = argparse.ArgumentParser()
  ap.add_argument("--iters", type=int, default=8)
  ap.add_argument("--envs", type=str, default="64,128,256,512,1024")
  args = ap.parse_args()
  counts = [int(x) for x in args.envs.split(",")]
  results = []
  for n in counts:
    logdir = ROOT / "logs" / f"sweep_{n}"
    out = ROOT / "logs" / f"sweep_{n}.out"
    out.parent.mkdir(parents=True, exist_ok=True)
    cmd = [PY, "-B", str(ROOT / "scripts" / "train.py"), "--num-envs", str(n),
           "--iterations", str(args.iters), "--log-dir", str(logdir)]
    print(f"=== RUN num_envs={n} iters={args.iters} ===", flush=True)
    with out.open("w") as fh:
      p = subprocess.run(cmd, stdout=fh, stderr=subprocess.STDOUT, cwd=str(ROOT))
    tail = out.read_text().splitlines()[-4:]
    ok = p.returncode == 0
    oom = "out of memory" in out.read_text().lower() or "cuda error" in out.read_text().lower()
    sf = steady_fps(logdir) if ok else None
    rec = {"num_envs": n, "exit": p.returncode, "ok": ok, "oom": oom,
           "physics_fps": round(sf["total_fps"] * 50, 1) if sf else None,
           **(sf or {}), "tail": tail}
    results.append(rec)
    print(json.dumps(rec), flush=True)
    (ROOT / "logs" / "scaling_results.json").write_text(json.dumps(results, indent=2))
  print("SWEEP_DONE", flush=True)


if __name__ == "__main__":
  main()