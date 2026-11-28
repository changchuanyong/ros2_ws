"""Train the CPU-baseline DroQ recipe on the existing mjlab GPU piano task."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
import time

os.environ.setdefault("MUJOCO_GL", "egl")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import torch
from mjlab.envs import ManagerBasedRlEnv
from piano_env.piano_env_cfg import make_piano_env_cfg
from droq_core import DroQ, Replay, HIDDEN, GAMMA, TAU, DROPOUT, LEARNING_RATE, to_qdes

DEVICE = "cuda:0"


def run(args):
  cfg = make_piano_env_cfg(args.num_envs)
  cfg.auto_reset = False
  env = ManagerBasedRlEnv(cfg=cfg, device=DEVICE)
  try:
    train(env, cfg, args)
  finally:
    env.close()


def train(env, cfg, args):
  obs = env.reset(seed=args.seed)[0]["actor"]
  shape = (obs.shape[-1], env.action_manager.total_action_dim, HIDDEN)
  qmax = cfg.actions["press"].angle_max
  options = dict(num_envs=args.num_envs, seed=args.seed, warmup=args.warmup,
                 batch_size=args.batch_size, utd=args.utd, capacity=args.capacity,
                 gamma=GAMMA, tau=TAU, dropout=DROPOUT, learning_rate=LEARNING_RATE,
                 qmax=qmax, physics_dt=env.physics_dt, step_dt=env.step_dt,
                 reward="mjlab timed KP + FG + FA; preload v1 plus early-press v2 + first-step substep occupancy",
                 timeout_bootstrap=False)
  args.output.mkdir(parents=True, exist_ok=False)
  (args.output / "config.json").write_text(json.dumps(options, indent=2) + "\n")
  learner = DroQ(*shape[:2], DEVICE, shape[2])
  replay = Replay(args.capacity, *shape[:2], DEVICE)
  probe_obs = obs.clone()
  episode_step = 0
  steps = batches = updates = eps = 0
  if args.resume:
    data = torch.load(args.resume, weights_only=True, map_location=DEVICE)
    saved_options = dict(data["options"])
    previous_num_envs = saved_options.get("num_envs")
    if previous_num_envs in (16, 32, 64) and args.num_envs in (16, 32, 64):
      saved_options["num_envs"] = args.num_envs
    if saved_options["reward"] == "mjlab timed KP + FG + FA; preload v1 plus early-press v2":
      saved_options["reward"] = options["reward"]
    if data["shape"] != shape or saved_options != options:
      raise ValueError("Checkpoint does not match the collector or learner configuration")
    learner.load_state_dict(data["learner"])
    replay.load_state_dict(data["replay"])
    steps, batches, updates, eps = (data["counts"][k] for k in
                                    ("transitions", "batch_steps", "updates", "episodes"))
    if steps >= args.steps:
      raise ValueError("Resume target must exceed checkpoint transitions")
    probe_obs = data["probe_obs"]
    # Physics and contact warm-start state are not serialized. Resume learning
    # from the saved replay/optimizers/RNG, but begin collection at a fresh reset.
    torch.set_rng_state(data["cpu_rng"].cpu())
    torch.cuda.set_rng_state(data["cuda_rng"].cpu(), DEVICE)
    print("DROQ_RESUME", json.dumps({"checkpoint": str(args.resume),
          "collector": "fresh_reset", "previous_num_envs": previous_num_envs,
          "num_envs": args.num_envs, **data["counts"]}), flush=True)
  checkpoints = set(args.milestone) | {args.steps}
  if any(s <= steps or s > args.steps or (s - steps) % args.num_envs for s in checkpoints):
    raise ValueError("Checkpoints must be reachable from the starting transition count by full batches")
  start_steps = steps
  start = time.monotonic()
  sim_s = update_s = 0.
  taps = torch.zeros(3, device=DEVICE)
  kp = cfg.rewards["key_press"].params
  limit = cfg.rewards["joint_limit"]
  coll = cfg.rewards["collision"]
  last_loss = None
  stats = args.output / "training.jsonl"
  while steps < args.steps:
    tick = time.monotonic()
    with torch.no_grad():
      snapshot = obs.clone()
      if steps < args.warmup:
        action = torch.rand((args.num_envs, shape[1]), device=DEVICE) * 2 - 1
      else:
        action, _ = learner.actor(obs)
      next_groups, reward, term, timeout, _ = env.step(to_qdes(action, qmax))
      next_obs = next_groups["actor"]
      if not bool(torch.isfinite(next_obs).all() & torch.isfinite(reward).all()):
        raise RuntimeError(f"Nonfinite transition at {steps}")
      replay.add(snapshot, action, reward, next_obs, term, timeout)
      taps[0] += (env.sim.data.qpos[:, kp["key_qadr"]] > kp["press_threshold"]).sum()
      taps[1] += coll.func(env, **coll.params).sum()
      taps[2] += limit.func(env, **limit.params).sum()
      episode_step += 1
      # Fixed-duration deterministic note task; all worlds start/end together.
      if bool((term | timeout).any()):
        if bool(term.any()) or not bool(timeout.all()):
          raise RuntimeError("Unexpected asynchronous reset or termination")
        eps += args.num_envs
        episode_step = 0
        obs = env.reset()[0]["actor"]
      else:
        obs = next_obs
    torch.cuda.synchronize(DEVICE)
    sim_s += time.monotonic() - tick
    eligible = max(0, steps + args.num_envs - max(steps, args.warmup))
    steps += args.num_envs
    batches += 1
    tick = time.monotonic()
    if eligible and replay.size >= args.batch_size:
      for _ in range(eligible * args.utd):
        last_loss = learner.update(replay.sample(args.batch_size))
        updates += 1
    torch.cuda.synchronize(DEVICE)
    update_s += time.monotonic() - tick
    if steps % 200 == 0 or steps in checkpoints:
      elapsed = time.monotonic() - start
      counts = dict(transitions=steps, batch_steps=batches, updates=updates, episodes=eps)
      rec = dict(**counts, wall_s=elapsed, collect_s=sim_s, update_s=update_s,
                 transitions_per_s=(steps - start_steps) / elapsed,
                 critic_loss_actor_loss_alpha=last_loss.tolist() if last_loss is not None else None,
                 press_collision_limit_policy_samples=taps.to(torch.long).tolist())
      line = json.dumps(rec, allow_nan=False)
      with stats.open("a", encoding="utf-8") as stream:
        stream.write(line + "\n")
      print("DROQ_PROGRESS", line, flush=True)
    if steps in checkpoints:
      with torch.no_grad():
        probe_action = learner.actor(probe_obs, deterministic=True)[0]
      path = args.output / f"droq_{steps}.pt"
      temporary = path.with_suffix(".partial")
      torch.save(dict(shape=shape, learner=learner.state_dict(), replay=replay.state_dict(),
                      probe_obs=probe_obs, probe_action=probe_action, qmax=qmax,
                      counts=counts, options=options, episode_step=episode_step,
                      cpu_rng=torch.get_rng_state(),
                      cuda_rng=torch.cuda.get_rng_state(DEVICE)), temporary)
      temporary.replace(path)
      print("DROQ_CHECKPOINT", path, flush=True)


def main():
  p = argparse.ArgumentParser(description=__doc__)
  p.add_argument("--output", required=True, type=Path)
  p.add_argument("--resume", type=Path)
  p.add_argument("--seed", type=int, default=7)
  p.add_argument("--num-envs", type=int, default=4)
  p.add_argument("--steps", type=int, default=20000, help="aggregate transitions, including warmup")
  p.add_argument("--warmup", type=int, default=500)
  p.add_argument("--batch-size", type=int, default=256)
  p.add_argument("--capacity", type=int, default=20000)
  p.add_argument("--utd", type=int, default=1, help="critic/actor/temperature update triplets per transition")
  p.add_argument("--milestone", type=int, nargs="*", default=[5000, 10000, 20000])
  args = p.parse_args()
  budgets = [args.steps, *(s for s in args.milestone if s <= args.steps)]
  if (args.num_envs <= 0 or args.steps <= 0 or args.warmup < 0 or args.batch_size <= 0
      or args.capacity < max(args.batch_size, args.num_envs) or args.utd <= 0
      or any(s <= 0 or (not args.resume and s % args.num_envs) for s in budgets)):
    p.error("Check dimensions and budgets; fresh runs require budgets divisible by num-envs")
  run(args)


if __name__ == "__main__":
  main()
