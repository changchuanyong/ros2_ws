import sys
from pathlib import Path
import numpy as np
sys.path.insert(0, "/home/dianjinglab/rm75_contact_feedback_20261113/timing_generalization")
from train_multikey import make_env
import mujoco
notes = [(0.5, 0.255, 60)]
raw, env = make_env(notes, seed=7)
ph = raw.physics
m = ph.model.ptr
# key 60 geoms via the piano entity binding
task = env.task if hasattr(env, "task") else None
print("ngeom", m.ngeom)
for i in range(m.ngeom):
    n = mujoco.mj_id2name(m, mujoco.mjtObj.mjOBJ_GEOM, i) or ""
    if "key" in n and ("60" in n):
        print("geom", i, n, "type", m.geom_type[i], "contype", m.geom_contype[i],
              "conaff", m.geom_conaffinity[i], "body", m.geom_bodyid[i], "size", m.geom_size[i])
# pad
for i in range(m.ngeom):
    n = mujoco.mj_id2name(m, mujoco.mjtObj.mjOBJ_GEOM, i) or ""
    if "right_collision_22" in n:
        print("pad", i, n, "contype", m.geom_contype[i], "conaff", m.geom_conaffinity[i])
raw.close()