"""Native mjlab PPO training for the piano single-note task + throughput probe.

Builds the Manager-based env, wraps it for rsl_rl, and runs MjlabOnPolicyRunner
(native PPO). Measures REAL end-to-end training throughput (collection + learner,
GPU zero-copy) so it can be compared against the CPU multiprocess baseline.

Run in conda mjlab on Jetson:
  python -B scripts/train.py --num-envs 64 --iterations 100
"""
import os
os.environ.setdefault("MUJOCO_GL", "egl")
os.environ.setdefault("CUDA_VISIBLE_DEVICES", "0")
import argparse
import sys
import time
from dataclasses import asdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import torch
from mjlab.envs import ManagerBasedRlEnv
from mjlab.rl import MjlabOnPolicyRunner, RslRlVecEnvWrapper
from piano_env.piano_env_cfg import make_piano_env_cfg, piano_ppo_runner_cfg


def main():
  ap = argparse.ArgumentParser()
  ap.add_argument("--num-envs", type=int, default=64)
  ap.add_argument("--iterations", type=int, default=100)
  ap.add_argument("--ik-frequency", type=float, default=1000.0)
  ap.add_argument("--log-dir", type=str, default="logs/piano_single_note")
  args = ap.parse_args()

  cfg = make_piano_env_cfg(num_envs=args.num_envs, ik_frequency=args.ik_frequency)
  agent = piano_ppo_runner_cfg()
  agent.max_iterations = args.iterations
  log_dir = Path(args.log_dir)
  log_dir.mkdir(parents=True, exist_ok=True)

  env = ManagerBasedRlEnv(cfg=cfg, device="cuda:0")
  env = RslRlVecEnvWrapper(env, clip_actions=agent.clip_actions)
  runner = MjlabOnPolicyRunner(env, asdict(agent), str(log_dir), "cuda:0")

  torch.cuda.synchronize()
  t0 = time.perf_counter()
  runner.learn(num_learning_iterations=args.iterations, init_at_random_ep_len=True)
  torch.cuda.synchronize()
  dt = time.perf_counter() - t0

  steps_per_iter = args.num_envs * agent.num_steps_per_env
  total_env_steps = steps_per_iter * args.iterations
  fps = total_env_steps / dt
  physics_fps = fps * cfg.decimation
  print("THROUGHPUT_RESULT", {
    "num_envs": args.num_envs,
    "ik_frequency": args.ik_frequency,
    "iterations": args.iterations,
    "wall_s": round(dt, 3),
    "env_steps_per_s": round(fps, 1),
    "physics_steps_per_s": round(physics_fps, 1),
    "ms_per_iter": round(dt / args.iterations * 1000, 2),
  })
  env.close()


if __name__ == "__main__":
  main()