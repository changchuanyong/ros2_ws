"""Smoke test: build the piano env, reset, step with a fixed press command.

Validates entity wiring, hierarchical action term (IK + impedance + force),
contact sensor refresh, and finite dynamics before PPO. Run in conda mjlab.
"""
import os
os.environ.setdefault("MUJOCO_GL", "egl")
import argparse
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import torch
from mjlab.envs import ManagerBasedRlEnv
from piano_env.piano_env_cfg import make_piano_env_cfg, TARGET_KEY


def main():
  ap = argparse.ArgumentParser()
  ap.add_argument("--curriculum", type=str, default="timed", choices=["timed", "press_skill"])
  ap.add_argument("--num-envs", type=int, default=4)
  args = ap.parse_args()
  cfg = make_piano_env_cfg(num_envs=args.num_envs, curriculum=args.curriculum)
  env = ManagerBasedRlEnv(cfg=cfg, device="cuda:0")
  print("curriculum", args.curriculum, "physics_dt", env.physics_dt, "decimation", cfg.decimation, "step_dt", env.step_dt)
  print("obs space", env.observation_space)
  print("action space", env.action_space)
  obs, info = env.reset()
  print("reset obs shape", obs["actor"].shape if isinstance(obs, dict) else obs.shape)
  for sname in ("pad_contact", "arm_key_contact"):
    s = env.scene.sensors.get(sname)
    shp = tuple(s.data.found.shape) if (s is not None and s.data.found is not None) else None
    print(f"sensor {sname} found.shape={shp}")
  key_qadr = cfg.rewards["key_press"].params["key_qadr"]
  # Step through the note window with a press command qdes=0.04.
  action = torch.full((env.num_envs, 1), 0.04, device=env.device)
  for i in range(40):  # 40 policy steps = 2 s
    obs, rew, term, trunc, info = env.step(action)
    if i % 5 == 0:
      q = env.sim.data.qpos[:, key_qadr]
      print(f"step {i} t={env._sim_step_counter*env.physics_dt:.3f} "
            f"key_q={q.mean().item():.4f} rew={rew.mean().item():.3f} "
            f"term={term.any().item()} trunc={trunc.any().item()}")
    if i == 12:  # inside the note window: snapshot each reward term on real GPU tensors
      parts = {n: float(t.func(env, **t.params).mean()) for n, t in cfg.rewards.items()}
      print("reward_terms", {k: round(v, 4) for k, v in parts.items()})
  print("SMOKE_OK finite_obs", bool(torch.isfinite(obs['actor'] if isinstance(obs, dict) else obs).all()))
  env.close()


if __name__ == "__main__":
  main()