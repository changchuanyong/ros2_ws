"""IK-frequency sweep: press quality + collection throughput at 1000/500/200/100 Hz.

Physics, force feedback and impedance stay at 1 kHz; only the DLS IK solve cadence
changes (qref held between solves). For each frequency this runs a fixed-qdes press
probe and reports key depression, contact force and collection policy-steps/s, so
we can see the throughput gain AND whether pressing still works at lower IK rates.

Run in conda mjlab on Jetson:
  python -B scripts/sweep_ik.py --num-envs 64 --steps 40
"""
import os
os.environ.setdefault("MUJOCO_GL", "egl")
os.environ.setdefault("CUDA_VISIBLE_DEVICES", "0")
import argparse
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import torch
from mjlab.envs import ManagerBasedRlEnv
from piano_env.piano_env_cfg import make_piano_env_cfg


def probe(freq, num_envs, steps, qdes):
  cfg = make_piano_env_cfg(num_envs=num_envs, ik_frequency=freq)
  env = ManagerBasedRlEnv(cfg=cfg, device="cuda:0")
  env.reset()
  key_qadr = cfg.rewards["key_press"].params["key_qadr"]
  sensor = env.scene.sensors.get("pad_contact")
  action = torch.full((num_envs, 1), qdes, device=env.device)
  for _ in range(3):
    env.step(action)  # warmup
  torch.cuda.synchronize()
  t0 = time.perf_counter()
  key_q_max = 0.0
  force_sum = 0.0
  force_n = 0
  for _ in range(steps):
    env.step(action)
    q = env.sim.data.qpos[:, key_qadr]
    key_q_max = max(key_q_max, float(q.max().item()))
    if sensor is not None and sensor.data.force is not None:
      f = sensor.data.force
      fn = f[..., 2].sum(-1).clamp(min=0.0) if sensor.data.normal is None else (f * sensor.data.normal).sum(-1).sum(-1).clamp(min=0.0)
      force_sum += float(fn.mean().item())
      force_n += 1
  torch.cuda.synchronize()
  wall = time.perf_counter() - t0
  env.close()
  return {"ik_frequency": freq, "num_envs": num_envs, "steps": steps,
          "wall_s": round(wall, 3), "policy_steps_per_s": round(steps / wall, 3),
          "aggregate_env_steps_per_s": round(steps / wall * num_envs, 1),
          "key_q_max": round(key_q_max, 5),
          "mean_contact_force_N": round(force_sum / max(force_n, 1), 3)}


def main():
  ap = argparse.ArgumentParser()
  ap.add_argument("--num-envs", type=int, default=64)
  ap.add_argument("--steps", type=int, default=40)
  ap.add_argument("--qdes", type=float, default=0.04)
  ap.add_argument("--freqs", type=str, default="1000,500,200,100")
  args = ap.parse_args()
  results = []
  for f in [float(x) for x in args.freqs.split(",")]:
    rec = probe(f, args.num_envs, args.steps, args.qdes)
    results.append(rec)
    print("IK_RESULT", json.dumps(rec), flush=True)
  out = Path(__file__).resolve().parent.parent / "logs" / "ik_results.json"
  out.parent.mkdir(parents=True, exist_ok=True)
  out.write_text(json.dumps(results, indent=2))
  print("IK_SWEEP_DONE", flush=True)


if __name__ == "__main__":
  main()