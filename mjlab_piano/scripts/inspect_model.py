"""Inspect stage.xml joint layout / limits / collision geoms for reward design.

Run with the mjlab conda python (mujoco only, no torch). Prints:
- key joints (white/black_joint_<note>) id, qposadr, range -> confirm contiguity
- arm joints right_joint1..7 id, qposadr, range
- collision geoms right_collision_* contype/conaffinity
- target key 60 activation threshold (limit - rad(0.5)) used by eval.
"""
import math
import mujoco

XML = "/home/dianjinglab/mjlab_piano_assets/stage.xml"
m = mujoco.MjModel.from_xml_path(XML)


def jid(name):
    return mujoco.mj_name2id(m, mujoco.mjtObj.mjOBJ_JOINT, name)


print("=== njnt", m.njnt, "nq", m.nq, "ngeom", m.ngeom)
print("=== KEY JOINTS (note: id qadr lo hi) ===")
key_rows = []
for note in range(21, 109):
    for pref in ("piano/white_joint_", "piano/black_joint_"):
        j = jid(f"{pref}{note}")
        if j >= 0:
            adr = int(m.jnt_qposadr[j])
            lo, hi = m.jnt_range[j]
            key_rows.append((note, j, adr, float(lo), float(hi)))
            break
for note, j, adr, lo, hi in key_rows:
    print(f"note={note:3d} id={j:3d} qadr={adr:3d} range=[{lo:.6f},{hi:.6f}]")
adrs = [r[2] for r in key_rows]
print("key qadr contiguous?", adrs == list(range(min(adrs), min(adrs) + len(adrs))),
      "min", min(adrs), "max", max(adrs), "count", len(adrs))
print("qadr==note for all keys?", all(r[2] == r[0] for r in key_rows))

print("=== ARM JOINTS ===")
for i in range(1, 8):
    j = jid(f"right_joint{i}")
    if j < 0:
        j = jid(f"right_rm75_l20/right_joint{i}")
    if j >= 0:
        adr = int(m.jnt_qposadr[j])
        lo, hi = m.jnt_range[j]
        print(f"right_joint{i} id={j} qadr={adr} range=[{lo:.4f},{hi:.4f}] limited={bool(m.jnt_limited[j])}")

print("=== TARGET KEY 60 ===")
for pref in ("piano/white_joint_", "piano/black_joint_"):
    j = jid(f"{pref}60")
    if j >= 0:
        hi = float(m.jnt_range[j][1])
        print(f"{pref}60 id={j} qadr={int(m.jnt_qposadr[j])} limit={hi:.8f} "
              f"press_thr(0.5deg)={hi - math.radians(0.5):.8f} release_thr(1.0deg)={hi - math.radians(1.0):.8f}")

print("=== COLLISION GEOMS right_collision_* ===")
for g in range(m.ngeom):
    name = mujoco.mj_id2name(m, mujoco.mjtObj.mjOBJ_GEOM, g)
    if name and "right_collision" in name:
        print(f"geom {g} {name} contype={m.geom_contype[g]} conaffinity={m.geom_conaffinity[g]}")