"""Small-budget PPO verification with independent playing eval every save_interval.

Native mjlab PPO (MjlabOnPolicyRunner), 1024 envs, existing hierarchical control. Budget
defaults to 20 iterations; a checkpoint is saved every 5 iterations and IMMEDIATELY scored
by an independent deterministic rollout in a SEPARATE eval env (eval_play.evaluate_policy),
recording F1 / onset / release / false-press / collision / contact force — not training
reward. If the CPU baseline playing level is reached early, training stops.

The eval hooks the runner's save() (called inside learn at it % save_interval == 0), uses a
separate env so training obs continuity is untouched, and restores alg.train_mode() so PPO
exploration is unaffected. Resume loads the latest checkpoint to preserve progress.

Run in conda mjlab on Jetson:
  python -B scripts/train_and_eval.py --num-envs 1024 --iterations 20 --resume \
      --log-dir logs/piano_formal_1024
"""
from __future__ import annotations

import os
os.environ.setdefault("MUJOCO_GL", "egl")
os.environ.setdefault("CUDA_VISIBLE_DEVICES", "0")
import argparse
import json
import sys
import time
from dataclasses import asdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import torch
from mjlab.envs import ManagerBasedRlEnv
from mjlab.rl import MjlabOnPolicyRunner, RslRlVecEnvWrapper
from piano_env.piano_env_cfg import make_piano_env_cfg, piano_ppo_runner_cfg
from eval_play import build_eval_env, key_table, evaluate_policy


class StopTraining(Exception):
  """Raised inside save() when the CPU playing level is reached (early stop)."""


def reached_cpu_level(m: dict) -> bool:
  """CPU baseline: F1>=0.909, onset/release MAE<=10 ms, 0 collision, 0 false press."""
  f1 = m.get("f1") or 0.0
  on = m.get("onset_mae")
  rel = m.get("release_mae")
  return (f1 >= 0.909 and on is not None and on <= 0.01
          and rel is not None and rel <= 0.01
          and m.get("collision_rate", 1.0) == 0.0
          and m.get("false_press_mean", 1.0) == 0.0)


class PianoEvalRunner(MjlabOnPolicyRunner):
  """MjlabOnPolicyRunner that runs independent playing eval at each checkpoint save."""

  def attach_eval(self, eval_env, eval_cfg, kt, clip_actions, num_envs, metrics_path, early_stop=True):
    self._eval_env = eval_env
    self._eval_cfg = eval_cfg
    self._kt = kt
    self._clip = clip_actions
    self._train_num_envs = num_envs
    self._metrics_path = Path(metrics_path)
    self._early_stop = early_stop
    self.eval_records = []

  def save(self, path: str, infos=None) -> None:
    super().save(path, infos)
    if getattr(self, "_eval_env", None) is None:
      return
    it = self.current_learning_iteration
    steps_per_iter = self._train_num_envs * self.cfg["num_steps_per_env"]
    policy = self.get_inference_policy(device=self.device)  # sets alg.eval_mode()
    try:
      m = evaluate_policy(policy, self._eval_env, self._eval_cfg, self._kt, self._clip)
    finally:
      self.alg.train_mode()  # restore PPO exploration mode for the next rollout
    m["iter"] = it
    m["updates_completed"] = it + 1
    m["num_steps_per_env"] = self.cfg["num_steps_per_env"]
    m["steps_per_iter"] = steps_per_iter
    m["cumulative_env_steps"] = (it + 1) * steps_per_iter
    m["checkpoint"] = path
    m["reached_cpu_level"] = reached_cpu_level(m)
    self.eval_records.append(m)
    with self._metrics_path.open("a") as f:
      f.write(json.dumps(m, default=str) + "\n")
    print(f"EVAL_AT_ITER {it} f1={m['f1']:.4f} onset_mae={m['onset_mae']} "
          f"release_mae={m['release_mae']} false={m['false_press_mean']:.3f} "
          f"coll={m['collision_rate']:.3f} force_max={m['force_max_mean']:.3f} "
          f"depth={m['key_depth_max_mean']:.4f} cum_steps={m['cumulative_env_steps']} "
          f"cpu_level={m['reached_cpu_level']}", flush=True)
    if self._early_stop and m["reached_cpu_level"]:
      raise StopTraining(f"CPU playing level reached at iter {it}")


def latest_checkpoint(log_dir: Path):
  pts = sorted(log_dir.glob("model_*.pt"), key=lambda p: int(p.stem.split("_")[1]))
  return str(pts[-1]) if pts else None


def main():
  ap = argparse.ArgumentParser()
  ap.add_argument("--num-envs", type=int, default=1024)
  ap.add_argument("--iterations", type=int, default=20)
  ap.add_argument("--eval-envs", type=int, default=16)
  ap.add_argument("--save-interval", type=int, default=5)
  ap.add_argument("--resume", action="store_true")
  ap.add_argument("--no-early-stop", action="store_true")
  ap.add_argument("--log-dir", type=str, default="logs/piano_formal_1024")
  ap.add_argument("--curriculum", type=str, default="timed", choices=["timed", "press_skill"],
                  help="KP reward stage: press_skill (stage 1 press-hold) or timed (stage 2 / Directive B).")
  ap.add_argument("--init-checkpoint", type=str, default=None,
                  help="Load a specific checkpoint into a fresh log dir and reset iteration to 0 "
                       "(curriculum stage promotion, e.g. stage 1 -> stage 2).")
  args = ap.parse_args()

  cfg = make_piano_env_cfg(num_envs=args.num_envs, curriculum=args.curriculum)
  agent = piano_ppo_runner_cfg()
  agent.max_iterations = args.iterations
  agent.save_interval = args.save_interval
  log_dir = Path(args.log_dir)
  log_dir.mkdir(parents=True, exist_ok=True)

  env = ManagerBasedRlEnv(cfg=cfg, device="cuda:0")
  wrapped = RslRlVecEnvWrapper(env, clip_actions=agent.clip_actions)
  runner = PianoEvalRunner(wrapped, asdict(agent), str(log_dir), "cuda:0")

  start_it = 0
  if args.init_checkpoint:
    runner.load(args.init_checkpoint, map_location="cuda:0")
    runner.current_learning_iteration = 0
    start_it = 0
    print(f"INIT_FROM {args.init_checkpoint} (weights loaded, iteration reset to 0; "
          f"curriculum={args.curriculum})", flush=True)
  elif args.resume:
    ckpt = latest_checkpoint(log_dir)
    if ckpt:
      runner.load(ckpt, map_location="cuda:0")
      start_it = runner.current_learning_iteration
      print(f"RESUMED from {ckpt} (current_learning_iteration={start_it})", flush=True)
    else:
      print("RESUME requested but no checkpoint found; starting fresh.", flush=True)

  # Independent eval env (separate from training; small since reset has no randomization
  # and the deterministic policy gives identical envs — kept >1 for numerical redundancy).
  eval_env, eval_cfg = build_eval_env(args.eval_envs)
  kt = key_table(eval_env)
  metrics_path = log_dir / "eval_metrics.jsonl"
  runner.attach_eval(eval_env, eval_cfg, kt, agent.clip_actions, args.num_envs,
                     metrics_path, early_stop=not args.no_early_stop)

  steps_per_iter = args.num_envs * agent.num_steps_per_env
  print(f"SAMPLING num_steps_per_env={agent.num_steps_per_env} num_envs={args.num_envs} "
        f"steps_per_iter={steps_per_iter} budget_iters={args.iterations} "
        f"cumulative_env_steps={steps_per_iter * args.iterations} "
        f"save_interval={agent.save_interval} curriculum={args.curriculum}", flush=True)

  torch.cuda.synchronize()
  t0 = time.perf_counter()
  stopped_early = False
  try:
    runner.learn(num_learning_iterations=args.iterations, init_at_random_ep_len=(start_it == 0))
  except StopTraining as e:
    stopped_early = True
    print(f"EARLY_STOP {e}", flush=True)
  finally:
    torch.cuda.synchronize()
    dt = time.perf_counter() - t0
    try:
      runner.logger.stop_logging_writer()
    except Exception:
      pass

  done_updates = runner.current_learning_iteration + 1
  total_env_steps = steps_per_iter * done_updates
  fps = total_env_steps / dt if dt > 0 else 0.0
  print("THROUGHPUT_RESULT", json.dumps({
    "num_envs": args.num_envs, "iterations_budget": args.iterations,
    "updates_completed": done_updates, "stopped_early": stopped_early,
    "wall_s": round(dt, 3), "env_steps_per_s": round(fps, 1),
    "physics_steps_per_s": round(fps * cfg.decimation, 1),
    "cumulative_env_steps": total_env_steps,
    "num_steps_per_env": agent.num_steps_per_env,
  }), flush=True)
  if runner.eval_records:
    last = runner.eval_records[-1]
    print("FINAL_EVAL", json.dumps(last, default=str), flush=True)
  eval_env.close()
  env.close()


if __name__ == "__main__":
  main()