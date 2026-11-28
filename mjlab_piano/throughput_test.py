"""Real piano model batch throughput test on GPU (mujoco_warp). Req 7."""
import os
os.environ.setdefault('MUJOCO_GL', 'egl')
import glob
import time
import mujoco
import mujoco_warp
import warp as wp

wp.init()
f = glob.glob('/home/dianjinglab/mjlab_piano_assets/*.xml')[0]
m = mujoco.MjModel.from_xml_path(f)
d = mujoco.MjData(m)
print('model nq=%d nv=%d nu=%d nbody=%d ngeom=%d timestep=%g' % (m.nq, m.nv, m.nu, m.nbody, m.ngeom, m.opt.timestep))

for N in [64, 256, 1024, 2048, 4096]:
    try:
        mw = mujoco_warp.put_model(m)
        dw = mujoco_warp.put_data(m, d, nworld=N)
        for _ in range(10):
            mujoco_warp.step(mw, dw)
        wp.synchronize()
        nsteps = 200
        t = time.monotonic()
        for _ in range(nsteps):
            mujoco_warp.step(mw, dw)
        wp.synchronize()
        dt = time.monotonic() - t
        print('N=%5d: %7.1f batch-steps/s | %9.0f world-steps/s | %6.2f ms/batch-step' % (
            N, nsteps / dt, N * nsteps / dt, dt / nsteps * 1000))
    except Exception as e:
        print('N=%5d FAILED: %s' % (N, repr(e)[:100]))