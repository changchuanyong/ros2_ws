"""Section-level wall-time profiler for the mjlab piano inner loop.

Wraps physics step, DLS IK (compute_dq), mjwarp.jac, mjwarp.mul_m,
torch.linalg.solve (impedance), contact-force read, and the whole apply_actions
with device-synchronised perf_counter timing. Device-wide sync makes the wall
time correct regardless of warp/torch stream split, which is the right metric
for a launch-bound workload. Run in conda mjlab on Jetson:

  python -B scripts/profile_inner.py --num-envs 64 --steps 10
"""
import os
os.environ.setdefault("MUJOCO_GL", "egl")
os.environ.setdefault("CUDA_VISIBLE_DEVICES", "0")
import argparse
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import torch
import mujoco_warp as mjwarp
from mjlab.envs import ManagerBasedRlEnv
from piano_env.piano_env_cfg import make_piano_env_cfg

ACC = {}


def timed(label, fn):
  def wrap(*a, **k):
    torch.cuda.synchronize()
    t0 = time.perf_counter()
    r = fn(*a, **k)
    torch.cuda.synchronize()
    dt = (time.perf_counter() - t0) * 1000.0
    e = ACC.setdefault(label, [0.0, 0])
    e[0] += dt
    e[1] += 1
    return r
  return wrap


def main():
  ap = argparse.ArgumentParser()
  ap.add_argument("--num-envs", type=int, default=64)
  ap.add_argument("--steps", type=int, default=10)
  ap.add_argument("--qdes", type=float, default=0.04)
  args = ap.parse_args()

  cfg = make_piano_env_cfg(num_envs=args.num_envs)
  env = ManagerBasedRlEnv(cfg=cfg, device="cuda:0")
  env.reset()
  term = env.action_manager.get_term("press")

  # Wrap inner sections (module attrs resolve at call time; instance methods shadow).
  term.compute_dq = timed("ik_compute_dq", term.compute_dq)
  term._contact_normal_force = timed("contact_force", term._contact_normal_force)
  mjwarp.jac = timed("mjwarp_jac", mjwarp.jac)
  mjwarp.mul_m = timed("mjwarp_mul_m", mjwarp.mul_m)
  torch.linalg.solve = timed("linalg_solve", torch.linalg.solve)
  env.sim.step = timed("physics_step", env.sim.step)
  term.apply_actions = timed("apply_total", term.apply_actions)

  action = torch.full((env.num_envs, 1), args.qdes, device=env.device)
  # Warmup (kernel cache / graph capture) excluded from accumulation.
  for _ in range(3):
    env.step(action)
  ACC.clear()
  torch.cuda.synchronize()
  t0 = time.perf_counter()
  for _ in range(args.steps):
    env.step(action)
  torch.cuda.synchronize()
  wall = time.perf_counter() - t0

  substeps = args.steps * cfg.decimation
  print("PROF_RESULT", {
    "num_envs": args.num_envs, "policy_steps": args.steps, "substeps": substeps,
    "wall_s": round(wall, 3),
    "policy_steps_per_s": round(args.steps / wall, 2),
    "ms_per_policy_step": round(wall / args.steps * 1000, 2),
  })
  print("SECTION_BREAKDOWN (mean ms per substep, count, total ms):")
  for label, (tot, cnt) in sorted(ACC.items(), key=lambda kv: -kv[1][0]):
    print(f"  {label:18s} mean_ms={tot / max(cnt,1):.4f} count={cnt} total_ms={tot:.1f}")
  inner = sum(ACC.get(k, [0, 0])[0] for k in
              ("ik_compute_dq", "mjwarp_jac", "mjwarp_mul_m", "linalg_solve", "contact_force"))
  apply_tot = ACC.get("apply_total", [0, 0])[0]
  phys = ACC.get("physics_step", [0, 0])[0]
  print(f"  apply_other(target/einsum/ctrl/syncs) total_ms={apply_tot - inner:.1f}")
  print(f"  SPLIT apply_total={apply_tot:.1f}ms physics={phys:.1f}ms "
        f"apply_share={100*apply_tot/max(apply_tot+phys,1e-9):.1f}%")
  env.close()


if __name__ == "__main__":
  main()