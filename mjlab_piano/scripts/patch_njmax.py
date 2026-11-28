"""One-shot surgical patch: size the mjwarp constraint/contact buffers explicitly.

The default njmax heuristic (~53) is far below the per-world nefc peak (~93+) seen
during PPO exploration, causing 1.6M 'nefc overflow' warnings (dropped constraints
-> inaccurate physics). Set nconmax/njmax=512 per world for headroom. Only the
SimulationCfg line is touched; the rest of the cfg is unchanged.
"""
import pathlib

f = pathlib.Path.home() / "mjlab_piano/piano_env/piano_env_cfg.py"
s = f.read_text()
old = "    sim=SimulationCfg(mujoco=MujocoCfg(timestep=0.001, integrator=\"implicitfast\")),"
new = "    sim=SimulationCfg(nconmax=512, njmax=512, mujoco=MujocoCfg(timestep=0.001, integrator=\"implicitfast\")),"
n = s.count(old)
assert n == 1, f"expected 1 match, got {n}"
f.write_text(s.replace(old, new))
print("PATCHED_NJMAX_512")