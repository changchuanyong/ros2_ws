"""Diagnose why the fingertip does not press key 60 under a fixed press command."""
import os
os.environ.setdefault("MUJOCO_GL", "egl")
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import torch
from mjlab.envs import ManagerBasedRlEnv
from piano_env.piano_env_cfg import make_piano_env_cfg, TARGET_KEY


def main():
  cfg = make_piano_env_cfg(num_envs=2)
  env = ManagerBasedRlEnv(cfg=cfg, device="cuda:0")
  env.reset()
  term = env.action_manager.get_term("press")
  key_qadr = cfg.rewards["key_press"].params["key_qadr"]
  site = term._site_global
  kg = term._key_geom
  print("key_qadr", key_qadr, "key_geom", kg, "site", site,
        "key_q", term._key_q, "key_d", term._key_d, "pad", term._pad_geom)
  print("support", term._support[0].tolist())
  print("gain", term._gain.tolist())
  action = torch.full((env.num_envs, 1), 0.04, device=env.device)
  for i in range(30):
    obs, rew, term_, trunc, info = env.step(action)
    if i % 3 == 0:
      d = env.sim.data
      tip = d.site_xpos[0, site].tolist()
      kp = d.geom_xpos[0, kg].tolist()
      sensor = env.scene.sensors.get("pad_contact")
      fn = sensor.data.force[0].tolist() if sensor.data.force is not None else None
      qarm = term._entity.data.joint_pos[0, term._joint_ids].tolist()
      qref = term._qref[0].tolist()
      kq = d.qpos[0, key_qadr].item()
      padp = d.geom_xpos[0, term._pad_geom].tolist()
      nacon = int(d.nacon[0].item()) if hasattr(d, "nacon") else -1
      print(f"i{i} tipz={tip[2]:.4f} padz={padp[2]:.4f} keyz={kp[2]:.4f} key_q={kq:.5f} "
            f"nacon={nacon} fn={fn} qarm0={qarm[0]:.3f}")
      if i == 6 and hasattr(d, "contact"):
        c = d.contact
        g1 = c.geom1[0].tolist() if hasattr(c, "geom1") else None
        g2 = c.geom2[0].tolist() if hasattr(c, "geom2") else None
        print("  contact geom1", g1, "geom2", g2)
  env.close()


if __name__ == "__main__":
  main()