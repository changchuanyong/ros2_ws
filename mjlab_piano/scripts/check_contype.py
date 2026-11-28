"""Verify the key contype=0->1 change introduces no spurious collisions.

Part A: run a fixed-qdes press in mjlab (keys contype=1) and collect the ACTUAL
contacting geom pairs (bare names) + min dist; flag any key-key or non-pad/key
pair that the CPU reference would not have.
Part B: static semantics — list contype/conaffinity of key/pad/link3 geoms and the
key-involving pairs ENABLED by MuJoCo's symmetric rule, for both the mjlab compiled
model and the raw CPU stage.xml, to show exactly what the contype change enables.

Run in conda mjlab on Jetson:
  python -B scripts/check_contype.py
"""
import os
os.environ.setdefault("MUJOCO_GL", "egl")
os.environ.setdefault("CUDA_VISIBLE_DEVICES", "0")
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import mujoco
import torch
from mjlab.envs import ManagerBasedRlEnv
from piano_env.piano_env_cfg import make_piano_env_cfg, STAGE_XML


def bare(name):
  return name.split("/")[-1] if name else "?"


def is_key(n):
  return n.startswith("white_key_geom_") or n.startswith("black_key_geom_")


def part_a():
  cfg = make_piano_env_cfg(num_envs=4)
  env = ManagerBasedRlEnv(cfg=cfg, device="cuda:0")
  env.reset()
  mj = env.sim.mj_model
  d = env.sim.data
  action = torch.full((4, 1), 0.04, device=env.device)
  pairs = {}
  max_nacon = 0
  for _ in range(40):
    env.step(action)
    # mjwarp uses a FLATTENED global contact buffer: nacon is the total across
    # all worlds; geom/dist/worldid are indexed by contact, filtered by worldid.
    nacon = int(d.nacon[0].item())
    max_nacon = max(max_nacon, nacon)
    if nacon == 0:
      continue
    g = d.contact.geom[:nacon].cpu().numpy()
    dist = d.contact.dist[:nacon].cpu().numpy()
    wid = d.contact.worldid[:nacon].cpu().numpy()
    for j in range(nacon):
      if int(wid[j]) != 0:  # analyze world 0 only (all envs identical press)
        continue
      g1, g2 = int(g[j, 0]), int(g[j, 1])
      n1, n2 = bare(mujoco.mj_id2name(mj, mujoco.mjtObj.mjOBJ_GEOM, g1)), bare(mujoco.mj_id2name(mj, mujoco.mjtObj.mjOBJ_GEOM, g2))
      key = tuple(sorted((n1, n2)))
      e = pairs.setdefault(key, [0, 1e9])
      e[0] += 1
      e[1] = min(e[1], float(dist[j]))
  env.close()
  print(f"PART_A max_total_nacon(all 4 worlds)={max_nacon}  (~{max_nacon//4}/env)")
  print("PART_A world-0 actual contact pairs (count, min_dist):")
  keykey = []
  for (n1, n2), (cnt, md) in sorted(pairs.items(), key=lambda kv: -kv[1][0]):
    tag = ""
    if is_key(n1) and is_key(n2):
      tag = "  <-- KEY-KEY (spurious?)"
      keykey.append((n1, n2))
    print(f"  {n1} x {n2}: count={cnt} min_dist={md:.5f}{tag}")
  print("PART_A key_key_pairs:", keykey if keykey else "NONE")
  return pairs


def enabled_key_pairs(m, label):
  # geoms of interest
  ids = {}
  for i in range(m.ngeom):
    n = bare(mujoco.mj_id2name(m, mujoco.mjtObj.mjOBJ_GEOM, i))
    if is_key(n) or n in ("right_collision_22", "right_collision_21"):
      ids[i] = n
  print(f"PART_B [{label}] contype/conaffinity of key/pad/link3 geoms (sample):")
  shown = 0
  for i, n in ids.items():
    if n in ("right_collision_22", "right_collision_21", "white_key_geom_60", "white_key_geom_61"):
      print(f"  {n}: contype={int(m.geom_contype[i])} conaffinity={int(m.geom_conaffinity[i])}")
      shown += 1
  # enabled pairs among these geoms via symmetric rule
  enabled = []
  il = list(ids.items())
  for a in range(len(il)):
    for b in range(a + 1, len(il)):
      i, ni = il[a]
      j, nj = il[b]
      ci, ai = int(m.geom_contype[i]), int(m.geom_conaffinity[i])
      cj, aj = int(m.geom_contype[j]), int(m.geom_conaffinity[j])
      if (ci & aj) | (cj & ai):
        enabled.append((ni, nj))
  kk = [(x, y) for x, y in enabled if is_key(x) and is_key(y)]
  print(f"PART_B [{label}] enabled key-involving pairs={len(enabled)} key-key_enabled={len(kk)}")
  return enabled, kk


def part_b():
  cfg = make_piano_env_cfg(num_envs=1)
  env = ManagerBasedRlEnv(cfg=cfg, device="cuda:0")
  mjlab_m = env.sim.mj_model
  env.close()
  cpu_m = mujoco.MjModel.from_xml_path(str(STAGE_XML))
  e1, kk1 = enabled_key_pairs(mjlab_m, "mjlab contype=0")
  e2, kk2 = enabled_key_pairs(cpu_m, "CPU raw contype=0")
  set1, set2 = set(map(tuple, map(sorted, e1))), set(map(tuple, map(sorted, e2)))
  print("PART_B pairs enabled in mjlab but NOT CPU:", sorted(set1 - set2)[:20], "..." if len(set1 - set2) > 20 else "")
  print("PART_B pairs enabled in CPU but NOT mjlab:", sorted(set2 - set1)[:20])


if __name__ == "__main__":
  part_a()
  part_b()
  print("CONTYPE_CHECK_DONE")