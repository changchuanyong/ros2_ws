"""Extract validated home posture (qpos by joint name) from the CPU env for key 60.

Runs make_env (multikey trainer) with a single key-60 note, resets, and dumps
qpos/qvel keyed by joint name so mjlab init_state can reproduce the reachable
posture (arm IK-fit + hand index extended). Run in conda robopianist-rm75.
"""
import json
import sys
from pathlib import Path
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
from train_multikey import make_env, CLEAN_KEYS  # noqa: E402

notes = [(0.5, 0.255, 60)]
raw, env = make_env(notes, seed=7)
ph = raw.physics
import mujoco  # noqa: E402
m = ph.model.ptr
out = {}
for i in range(m.njnt):
    name = mujoco.mj_id2name(m, mujoco.mjtObj.mjOBJ_JOINT, i)
    adr = m.jnt_qposadr[i]
    width = {0: 7, 1: 4, 2: 1, 3: 1}[m.jnt_type[i]]  # free/ball/hinge/slide
    out[name] = np.asarray(ph.data.qpos[adr:adr + width]).tolist()
Path('/home/dianjinglab/mjlab_piano_assets/home_posture_key60.json').write_text(json.dumps(out, indent=2))
site = mujoco.mj_name2id(m, mujoco.mjtObj.mjOBJ_SITE, 'right_rm75_l20/right_index_tip')
print('index_tip', np.round(ph.data.site_xpos[site], 4))
print('arm', np.round(ph.data.qpos[88:95], 4))
print('saved', len(out), 'joints')
raw.close()