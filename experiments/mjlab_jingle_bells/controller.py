"""Right-hand target changes layered over the frozen T-0070 inner loop."""

from dataclasses import dataclass
from hashlib import sha256
import importlib.util
import sys

import torch
import warp as wp


FROZEN_ACTION = "ae544bbac961f8d1a7d27678947004cc4b74c375ce9f9d7495c4fa747cf03872"
MIDI = (67, 69, 71, 72, 74)
HANDOFF_EARLY_S = 0.030


def adapt_frozen_controller(snapshot, output):
    original = (snapshot / "piano_env/piano_action.py").read_bytes()
    if sha256(original).hexdigest() != FROZEN_ACTION:
        raise ValueError("Wrong frozen low-level controller")
    text = original.decode().replace("\r\n", "\n")
    replacements = (
        ("    qdes = self._policy_qdes\n    press_frac",
         "    self._update_melody_target()\n"
         "    qdes = torch.where(self._moving, torch.minimum(self._policy_qdes, self._travel_press_limit),"
         " self._policy_qdes)\n    press_frac"),
        ("    q_key = qpos[:, self._key_q]\n    qvel_key = qvel[:, self._key_d]",
         "    q_key = qpos[self._worlds, self._target_q]\n"
         "    qvel_key = qvel[self._worlds, self._target_d]"),
        ("    rot = _ry(qdes) @ self._rot0",
         "    rot = _ry(qdes + self._target_tilt) @ self._rot0"),
        ("    target[:, 2] = target[:, 2] + gap - cfg.depth + correction",
         "    target[:, 2] = target[:, 2] + gap - cfg.depth + correction + self._travel_lift"),
        ("    pad, key = self._pad_geom, self._key_geom\n    pair =",
         "    pad = self._pad_geom\n"
         "    key = self._target_geom[self._contact_world.long().clamp(0, self.num_envs - 1)]\n"
         "    pair ="),
    )
    for before, after in replacements:
        if text.count(before) != 1:
            raise RuntimeError("Frozen controller changed at a supported substitution")
        text = text.replace(before, after)
    name = "_jingle_bells_frozen_action"
    path = output / "controller_snapshot.py"
    with path.open("x", encoding="utf-8", newline="\n") as stream:
        stream.write(text)
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module.HierarchicalPianoAction, module.HierarchicalPianoActionCfg


def make_controller(base_action, base_cfg):
    @dataclass(kw_only=True)
    class MelodyCfg(base_cfg):
        scores: tuple
        travel_times: tuple
        lift_heights: tuple
        pitch_by_key: tuple
        x_by_key: tuple
        approach_depths: tuple
        tail_lift_heights: tuple

        def build(self, env):
            return MelodyAction(self, env)

    class MelodyAction(base_action):
        def __init__(self, cfg, env):
            super().__init__(cfg, env)
            device, count = self.device, self.num_envs
            self._worlds = torch.arange(count, device=device)
            self._travel_times = torch.tensor(cfg.travel_times, device=device)
            self._lift_heights = torch.tensor(cfg.lift_heights, device=device)
            self._tilts = torch.deg2rad(torch.tensor(cfg.pitch_by_key, device=device))
            self._approach_depths = torch.tensor(cfg.approach_depths, device=device)
            self._has_tail_lift = any(cfg.tail_lift_heights)
            self._tail_lift_heights = torch.tensor(cfg.tail_lift_heights, device=device)
            width = max(map(len, cfg.scores))
            keys, start_times, end_times = [], [], []
            for score in cfg.scores:
                slots = [MIDI.index(note[0]) for note in score]
                keys.append(slots + [slots[-1]] * (width - len(score)))
                start_times.append([note[1] for note in score] + [float("inf")] * (width - len(score)))
                end_times.append([note[2] for note in score] + [float("inf")] * (width - len(score)))
            self._slots = torch.tensor(keys, device=device)
            self._starts = torch.tensor(start_times, device=device)
            self._ends = torch.tensor(end_times, device=device)
            self._last_note = torch.tensor([len(score) - 1 for score in cfg.scores], device=device)
            self._note = torch.zeros(count, dtype=torch.long, device=device)
            self._from_slot = self._slots[:, 0].clone()
            self._started = torch.full((count,), -1.0, device=device)
            self._tail_started = torch.full_like(self._started, -1.0)
            self._moving = torch.zeros(count, dtype=torch.bool, device=device)

            model = env.sim.mj_model
            idx = self._entity.indexing
            from math import radians
            from eval_play import RELEASE_DEG
            release_margin = radians(RELEASE_DEG)
            geoms, qs, ds, joints, offsets, release = [], [], [], [], [], []
            for midi in MIDI:
                key = midi - 21
                geom = int(idx.geom_ids[self._entity.find_geoms(f"white_key_geom_{key}")[0][0]])
                joint = self._entity.find_joints(f"white_joint_{key}")[0][0]
                qpos, dof = int(idx.joint_q_adr[joint]), int(idx.joint_v_adr[joint])
                hinge = int(model.body_jntadr[model.geom_bodyid[geom]])
                if model.jnt_qposadr[hinge] != qpos:
                    raise ValueError(f"Inconsistent key geometry/joint mapping for MIDI {midi}")
                size = model.geom_size[geom]
                geoms.append(geom)
                qs.append(qpos)
                ds.append(dof)
                joints.append(hinge)
                offsets.append([0.35 * size[0] + cfg.x_offset, 0, size[2]])
                release.append(model.jnt_range[hinge, 1] - release_margin)
            self._geoms = torch.tensor(geoms, device=device)
            self._qs = torch.tensor(qs, device=device)
            self._ds = torch.tensor(ds, device=device)
            self._joints = torch.tensor(joints, device=device)
            self._offsets = torch.tensor(offsets, device=device, dtype=torch.float32).expand(count, -1, -1).clone()
            self._offsets[:, :, 0] += torch.tensor(cfg.x_by_key, device=device)
            self._release = torch.tensor(release, device=device, dtype=torch.float32)
            self._anchors = [torch.zeros((count, len(MIDI), 3), device=device) for _ in range(3)]
            self._substep = 0

        def reset(self, env_ids=None):
            super().reset(env_ids)
            ids = slice(None) if env_ids is None else env_ids
            self._note[ids] = 0
            self._from_slot[ids] = self._slots[ids, 0]
            self._started[ids] = -1.0
            self._tail_started[ids] = -1.0
            self._moving[ids] = False
            self._normal_force[ids] = 0.

        def _lazy_init(self):
            reset = self._pending_reset[:, None, None].clone()
            super()._lazy_init()
            data = self._env.sim.data
            wp_data = self._env.sim.wp_data
            pivot = wp.to_torch(wp_data.xanchor)[:, self._joints]
            axis = wp.to_torch(wp_data.xaxis)[:, self._joints]
            mat = data.geom_xmat[:, self._geoms].reshape(self.num_envs, len(MIDI), 3, 3)
            surface = data.geom_xpos[:, self._geoms] + (mat @ self._offsets[..., None])[..., 0]
            radius = surface - pivot
            parallel = (axis * radius).sum(-1, keepdim=True) * axis
            radial = radius - parallel
            phase = -data.qpos[:, self._qs, None]
            radial0 = phase.cos() * radial + phase.sin() * torch.cross(axis, radial, dim=-1)
            for anchor, value in zip(self._anchors, (pivot + parallel, radial0, torch.cross(axis, radial0, dim=-1))):
                anchor.copy_(torch.where(reset, value, anchor))

        def process_actions(self, actions):
            super().process_actions(actions)
            self._substep = 0

        def _update_melody_target(self):
            dt = self._env.physics_dt
            self._substep += 1
            time = self._env.episode_length_buf * self._env.step_dt + self._substep * dt
            slot = self._slots[self._worlds, self._note]
            q = self._env.sim.data.qpos[self._worlds, self._qs[slot]]
            end = self._ends[self._worlds, self._note]
            # Switch only after a release near the scheduled boundary. A missed
            # note still progresses, and the independent assessor counts the miss.
            can_switch = ((time >= end - HANDOFF_EARLY_S) & (q <= self._release[slot]) &
                          (self._policy_qdes <= 0.02) & (self._note < self._last_note) & ~self._moving)
            next_note = torch.minimum(self._note + 1, self._last_note)
            next_slot = self._slots[self._worlds, next_note]
            change_key = can_switch & (next_slot != slot)
            self._from_slot.copy_(torch.where(change_key, slot, self._from_slot))
            self._started.copy_(torch.where(change_key, time, self._started))
            self._note.add_(can_switch.long())
            slot = self._slots[self._worlds, self._note]
            travel = self._travel_times[self._worlds, self._note]
            progress = ((time - self._started) / travel).clamp(0, 1)
            self._moving.copy_((self._started >= 0) & (progress < 1))
            # Lift before translating and lower only after reaching the next key.
            slide = ((progress - .20) / .60).clamp(0, 1)
            slide = slide.square() * (3 - 2 * slide)
            lift = torch.minimum(progress / .20, (1 - progress) / .20).clamp(0, 1)
            self._travel_lift = lift * self._lift_heights
            # The last note has no next key. Lift vertically once the policy asks
            # for release near the scored end and keep the hand clear after it.
            if self._has_tail_lift:
                tail_end = self._ends[self._worlds, self._last_note]
                tail_start = ((self._note == self._last_note) & (time >= tail_end - HANDOFF_EARLY_S) &
                              (self._policy_qdes <= .02) & (self._tail_started < 0))
                self._tail_started.copy_(torch.where(tail_start, time, self._tail_started))
                tail_progress = ((time - self._tail_started) / .045).clamp(0, 1)
                tail_ramp = tail_progress.square() * (3 - 2 * tail_progress)
                self._travel_lift += torch.where(self._tail_started >= 0, tail_ramp * self._tail_lift_heights, 0.)
            # Only lower towards the new key once the sideways trajectory is complete.
            # The cap is below the force phase threshold and honours a zero command.
            self._travel_press_limit = self._approach_depths * ((progress - .80) / .20).clamp(0, 1)
            self._target_tilt = torch.where(
                self._moving, torch.lerp(self._tilts[self._worlds, self._from_slot],
                                         self._tilts[self._worlds, slot], slide),
                self._tilts[self._worlds, slot])
            for name, anchors in zip(("_surface_center", "_surface_radial", "_surface_tangent"), self._anchors):
                target = anchors[self._worlds, slot]
                source = anchors[self._worlds, self._from_slot]
                delta = torch.lerp(source, target, slide[:, None])
                getattr(self, name).copy_(torch.where(self._moving[:, None], delta, target))
            self._z_integral.masked_fill_(change_key, 0.)
            self._filtered_force.masked_fill_(change_key, 0.)
            self._target_q, self._target_d, self._target_geom = self._qs[slot], self._ds[slot], self._geoms[slot]

    return MelodyCfg
