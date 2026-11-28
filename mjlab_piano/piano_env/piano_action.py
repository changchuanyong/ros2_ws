"""Hierarchical piano action term for mjlab (GPU batched).

Policy outputs 1-dim press depth qdes at 20 Hz (process_actions); a 1 kHz inner
loop (apply_actions, per physics substep) reproduces the validated CPU control
law (hierarchical_env.py): key_surface target + DLS IK + operational-space
impedance + Z force feedback + force feedforward, then torque->position-servo
ctrl. All computation is batched torch [num_envs, ...] + mjwarp kernels; no
per-env Python loops. Reuses mjlab action indexing and Warp batched kinematics,
Jacobians and raw constraint forces. Does not modify framework core.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

import mujoco
import mujoco_warp as mjwarp
import torch
import warp as wp

from mjlab.envs.mdp.actions.differential_ik import DifferentialIKAction, DifferentialIKActionCfg
from mjlab.utils.lab_api.math import compute_pose_error, quat_from_matrix

if TYPE_CHECKING:
  from mjlab.entity import Entity
  from mjlab.envs import ManagerBasedRlEnv


def _smooth(x: torch.Tensor) -> torch.Tensor:
  x = x.clamp(0.0, 1.0)
  return x * x * (3.0 - 2.0 * x)


def _ry(angle: torch.Tensor) -> torch.Tensor:
  """Batched rotation about Y. angle [B] -> [B,3,3]."""
  c = torch.cos(angle); s = torch.sin(angle)
  B = angle.shape[0]
  R = torch.zeros(B, 3, 3, device=angle.device, dtype=angle.dtype)
  R[:, 0, 0] = c; R[:, 0, 2] = s
  R[:, 1, 1] = 1.0
  R[:, 2, 0] = -s; R[:, 2, 2] = c
  return R


@dataclass(kw_only=True)
class HierarchicalPianoActionCfg(DifferentialIKActionCfg):
  """Config for the hierarchical piano inner loop."""

  frame_name: str = "right_rm75_l20/right_index_tip"
  angle_max: float = 0.064
  normal_force: float = 1.35
  force_gain: float = 2.0
  force_damping: float = 40.0
  frequency: float = 50.0
  depth: float = 0.00015
  feedback: float = 0.08
  key_damping: float = 0.0005
  x_offset: float = 0.03
  target_key: int = 60
  pad_geom_name: str = "right_collision_22"
  fingertip_site_name: str = "right_index_tip"
  key_geom_prefix: str = "white_key_geom_"
  key_joint_prefix: str = "white_joint_"
  contact_sensor_name: str = "pad_contact"
  home_posture_path: str = "/home/dianjinglab/mjlab_piano_assets/home_posture_key60.json"
  """Joint-name -> qpos home posture; non-policy actuators held here each substep."""
  ik_substeps: int = 6
  """Maximum relinearized DLS iterations per IK solve."""
  ik_frequency: float = 1000.0
  """Independent IK solve frequency (Hz). Physics/force/impedance stay 1 kHz;
  IK solves every round(physics_hz/ik_frequency) substeps, qref held between."""

  def __post_init__(self):
    self.frame_type = "site"
    self.frame_name = self.fingertip_site_name
    self.use_relative_mode = False
    self.position_weight = 1.0
    self.orientation_weight = 0.08
    self.damping = 3.16e-4  # lambda^2 ~ 1e-7, matches CPU IK
    self.max_dq = 0.01
    self.joint_limit_weight = 0.0
    self.posture_weight = 0.0

  def build(self, env: ManagerBasedRlEnv) -> "HierarchicalPianoAction":
    return HierarchicalPianoAction(self, env)


class HierarchicalPianoAction(DifferentialIKAction):
  """1-dim qdes policy action; 1 kHz GPU inner loop (IK + impedance + force)."""

  cfg: HierarchicalPianoActionCfg
  _entity: Entity

  def __init__(self, cfg: HierarchicalPianoActionCfg, env: ManagerBasedRlEnv):
    super().__init__(cfg=cfg, env=env)
    B = self.num_envs
    dev = self.device
    # Override action dim to 1 (qdes); super set up IK buffers/joints.
    self._action_dim = 1
    self._raw_actions = torch.zeros(B, 1, device=dev)

    mj = self._env.sim.mj_model
    # Arm joint/dof ids (super resolved local joint_ids from actuator_names).
    self._arm_q = self._entity.indexing.joint_q_adr[self._joint_ids]
    self._arm_d = self._joint_dof_ids
    self._limit = self._entity.data.soft_joint_pos_limits[:, self._joint_ids, :]
    # Actuator gain/bias via GLOBAL actuator ids resolved through entity indexing
    # (position servos: gain=kp, bias=[0,-kp,-kv]). Prefix-agnostic.
    act_names = list(self._entity.actuator_names)
    arm_act_local = [act_names.index(n) for n in cfg.actuator_names]
    arm_act_global = self._entity.indexing.ctrl_ids[
      torch.tensor(arm_act_local, device=dev, dtype=torch.long)].tolist()
    self._gain = torch.tensor(mj.actuator_gainprm[arm_act_global, 0], device=dev, dtype=torch.float32)
    bias = mj.actuator_biasprm[arm_act_global, :3]
    self._bias0 = torch.tensor(bias[:, 0], device=dev, dtype=torch.float32)
    self._bias1 = torch.tensor(bias[:, 1], device=dev, dtype=torch.float32)
    self._bias2 = torch.tensor(bias[:, 2], device=dev, dtype=torch.float32)

    # Hold non-policy actuators (hand fingers + left arm/hand) at home posture.
    # Hold every actuated joint except the policy arm joints (prefix-agnostic).
    import json
    home_raw = json.loads(Path(cfg.home_posture_path).read_text())
    home = {k.split("/", 1)[-1]: v for k, v in home_raw.items()}  # mjlab strips entity prefix
    all_ids, all_names = self._entity.find_joints_by_actuator_names((".*",))
    arm_set = set(self._joint_ids.tolist())
    hold_pairs = [(i, n) for i, n in zip(all_ids, all_names) if i not in arm_set]
    hold_joint_ids = [i for i, _ in hold_pairs]
    hold_joint_names = [n for _, n in hold_pairs]
    self._hold_joint_ids = torch.tensor(hold_joint_ids, device=dev, dtype=torch.long)
    hold_vals = [float(home.get(n, [0.0])[0]) for n in hold_joint_names]
    self._hold_pos = torch.tensor(hold_vals, device=dev, dtype=torch.float32).unsqueeze(0).repeat(B, 1)

    # Key geom/joint global ids via entity indexing (bare names, prefix-agnostic).
    idx = self._entity.indexing
    kg_name = cfg.key_geom_prefix + str(cfg.target_key)
    kj_name = cfg.key_joint_prefix + str(cfg.target_key)
    self._key_geom = int(idx.geom_ids[self._entity.find_geoms(kg_name)[0][0]])
    kj_local = self._entity.find_joints(kj_name)[0][0]
    self._key_q = int(idx.joint_q_adr[kj_local])
    self._key_d = int(idx.joint_v_adr[kj_local])
    key_body = int(mj.geom_bodyid[self._key_geom])
    key_joint = int(mj.body_jntadr[key_body])
    if (mj.body_jntnum[key_body] != 1 or mj.jnt_type[key_joint] != mujoco.mjtJoint.mjJNT_HINGE
        or mj.jnt_qposadr[key_joint] != self._key_q):
      raise ValueError("Piano key geometry must have one hinge joint")
    self._key_joint = key_joint
    size = mj.geom_size[self._key_geom]
    self._surface_offset = torch.tensor([0.35 * size[0] + cfg.x_offset, 0, size[2]],
                                        device=dev, dtype=torch.float32)
    self._pad_geom = int(idx.geom_ids[self._entity.find_geoms(cfg.pad_geom_name)[0][0]])
    self._site_global = int(self._frame_id)
    pts = self._pad_vertices(mj)
    self._vertices = None if pts is None else torch.as_tensor(pts, device=dev, dtype=torch.float32)
    self._sphere_bottom = torch.tensor([0, 0, -mj.geom_size[self._pad_geom, 0]], device=dev, dtype=torch.float32)
    self._surface_center = torch.zeros((B, 3), device=dev)
    self._surface_radial = torch.zeros_like(self._surface_center)
    self._surface_tangent = torch.zeros_like(self._surface_center)

    # Per-env inner-loop state.
    self._policy_qdes = torch.zeros(B, device=dev)
    self._z_integral = torch.zeros(B, device=dev)
    self._filtered_force = torch.zeros(B, device=dev)
    self._qref = torch.zeros(B, 7, device=dev)
    self._prev_ref = torch.zeros(B, 7, device=dev)
    self._rot0 = torch.zeros(B, 3, 3, device=dev)
    self._support = torch.zeros(B, 3, device=dev)
    self._pending_reset = torch.ones(B, device=dev, dtype=torch.bool)
    self._initialized = False
    # Independent IK cadence: solve every _ik_period substeps, hold qref between.
    self._ik_counter = 0
    phys_hz = 1.0 / float(self._env.physics_dt)
    self._ik_period = max(1, int(round(phys_hz / cfg.ik_frequency)))

    # Jacobian buffers for impedance (full nv), reuse IK point/body buffers.
    nv = mj.nv
    with wp.ScopedDevice(self._env.sim.wp_device):
      self._imp_jacp_wp = wp.zeros((B, 3, nv), dtype=float)
      self._imp_jacr_wp = wp.zeros((B, 3, nv), dtype=float)
      self._kin = mjwarp.make_data(mj, nworld=B, nconmax=1, njmax=1)
    self._kin_qpos = wp.to_torch(self._kin.qpos)
    self._kin_site_pos = wp.to_torch(self._kin.site_xpos)
    self._kin_site_mat = wp.to_torch(self._kin.site_xmat)
    self._nominal_qpos = torch.zeros((B, mj.nq), device=dev)
    # Historical IK uses the compiled ranges, not a second soft-limit shrink.
    arm_joints = mj.actuator_trnid[arm_act_global, 0]
    self._ik_limit = torch.tensor(mj.jnt_range[arm_joints], device=dev, dtype=torch.float32)
    self._ik_damping = torch.eye(6, device=dev) * 1e-7
    self._imp_jacp = wp.to_torch(self._imp_jacp_wp)
    self._imp_jacr = wp.to_torch(self._imp_jacr_wp)
    self._accel_full = torch.zeros(B, nv, device=dev)
    self._Maccel = torch.zeros(B, nv, device=dev)
    # Cache warp views of the persistent buffers once (avoid per-substep wp.from_torch).
    with wp.ScopedDevice(self._env.sim.wp_device):
      self._accel_full_wp = wp.from_torch(self._accel_full)
      self._Maccel_wp = wp.from_torch(self._Maccel)
      data = self._env.sim.wp_data
      contact = data.contact
      capacity = contact.geom.shape[0]
      self._contact_ids = torch.arange(capacity, device=dev, dtype=torch.int32)
      self._contact_ids_wp = wp.from_torch(self._contact_ids)
      self._contact_wrench_wp = wp.zeros(capacity, dtype=wp.spatial_vector)
      self._contact_wrench = wp.to_torch(self._contact_wrench_wp)
      self._contact_geom = wp.to_torch(contact.geom)
      self._contact_world = wp.to_torch(contact.worldid)
      self._contact_efc = wp.to_torch(contact.efc_address)
      self._contact_count = wp.to_torch(data.nacon)
      self._normal_force = torch.zeros(B, device=dev)

  @property
  def action_dim(self) -> int:
    return 1

  @property
  def raw_action(self) -> torch.Tensor:
    return self._raw_actions

  def _pad_vertices(self, mj):
    gid = self._pad_geom
    kind = int(mj.geom_type[gid])
    if kind == mujoco.mjtGeom.mjGEOM_BOX:
      hx, hy, hz = mj.geom_size[gid]
      return [(sx*hx, sy*hy, sz*hz) for sx in (-1, 1) for sy in (-1, 1) for sz in (-1, 1)]
    if kind == mujoco.mjtGeom.mjGEOM_SPHERE:
      return None
    mid = int(mj.geom_dataid[gid])
    start, count = mj.mesh_vertadr[mid], mj.mesh_vertnum[mid]
    return mj.mesh_vert[start:start+count]

  def _lazy_init(self):
    """Capture reset reference poses without overwriting non-reset worlds."""
    data = self._env.sim.data
    reset = self._pending_reset[:, None]
    site_mat = data.site_xmat[:, self._site_global].reshape(-1, 3, 3)
    site_pos = data.site_xpos[:, self._site_global]
    self._rot0[:] = torch.where(reset[:, :, None], site_mat, self._rot0)
    wp_data = self._env.sim.wp_data
    pivot = wp.to_torch(wp_data.xanchor)[:, self._key_joint]
    axis = wp.to_torch(wp_data.xaxis)[:, self._key_joint]
    surface = (data.geom_xpos[:, self._key_geom] +
               data.geom_xmat[:, self._key_geom].reshape(-1, 3, 3) @ self._surface_offset)
    radius = surface - pivot
    parallel = (axis * radius).sum(-1, keepdim=True) * axis
    radial = radius - parallel
    phase = -data.qpos[:, self._key_q, None]
    radial0 = phase.cos() * radial + phase.sin() * torch.cross(axis, radial, dim=-1)
    self._surface_center[:] = torch.where(reset, pivot + parallel, self._surface_center)
    self._surface_radial[:] = torch.where(reset, radial0, self._surface_radial)
    self._surface_tangent[:] = torch.where(reset, torch.cross(axis, radial0, dim=-1), self._surface_tangent)
    gid = self._pad_geom
    gpos = data.geom_xpos[:, gid]
    if self._vertices is None:
      bottom = gpos + self._sphere_bottom
    else:
      gmat = data.geom_xmat[:, gid].reshape(-1, 3, 3)
      points = self._vertices @ gmat.transpose(1, 2) + gpos[:, None]
      index = points[:, :, 2].argmin(dim=1)
      bottom = points.gather(1, index[:, None, None].expand(-1,1,3))[:, 0]
    support = ((bottom - site_pos)[:, None] @ site_mat)[:, 0]
    self._support[:] = torch.where(reset, support, self._support)
    self._nominal_qpos[:] = torch.where(reset, data.qpos, self._nominal_qpos)
    q_arm = self._entity.data.joint_pos[:, self._joint_ids]
    self._qref[:] = torch.where(reset, q_arm, self._qref)
    self._prev_ref[:] = torch.where(reset, q_arm, self._prev_ref)
    self._pending_reset.zero_()
    self._initialized = True

  def _solve_reference_ik(self, pos, quat):
    """Historical 6-step DLS on a scratch model state, batched on the GPU."""
    self._kin_qpos.copy_(self._nominal_qpos)
    qref = self._qref
    done = torch.zeros_like(qref[:, :1], dtype=torch.bool)
    sim = self._env.sim
    ori = self.cfg.orientation_weight
    with wp.ScopedDevice(sim.wp_device):
      for _ in range(self.cfg.ik_substeps):
        self._kin_qpos[:, self._arm_q] = qref
        mjwarp.kinematics(sim.wp_model, self._kin)
        mjwarp.com_pos(sim.wp_model, self._kin)
        site_pos = self._kin_site_pos[:, self._site_global]
        site_mat = self._kin_site_mat[:, self._site_global].reshape(-1, 3, 3)
        ep, er = compute_pose_error(site_pos, quat_from_matrix(site_mat), pos, quat)
        err = torch.cat((ep, ori * er), dim=1)
        done = done | (err.square().sum(-1, keepdim=True) < 1e-12)
        self._point_torch[:] = site_pos
        mjwarp.jac(sim.wp_model, self._kin, self._jacp_wp, self._jacr_wp, self._point_wp, self._body_wp)
        jac = torch.cat((self._jacp_torch[:, :, self._arm_d], ori * self._jacr_torch[:, :, self._arm_d]), dim=1)
        jt = jac.transpose(1, 2)
        sol = torch.linalg.solve_ex(jac @ jt + self._ik_damping, err[:, :, None]).result
        dq = (jt @ sol)[:, :, 0].clamp(-self.cfg.max_dq, self.cfg.max_dq)
        bounded = (qref + dq).clamp(self._ik_limit[:, 0] + .002, self._ik_limit[:, 1] - .002)
        qref = torch.where(done, qref, bounded)
    return qref

  def process_actions(self, actions: torch.Tensor) -> None:
    self._raw_actions[:] = actions
    self._policy_qdes[:] = actions[:, 0].clamp(0.0, self.cfg.angle_max)

  def reset(self, env_ids=None) -> None:
    if env_ids is None:
      env_ids = slice(None)
    self._raw_actions[env_ids] = 0.0
    self._policy_qdes[env_ids] = 0.0
    self._z_integral[env_ids] = 0.0
    self._filtered_force[env_ids] = 0.0
    self._pending_reset[env_ids] = True
    self._initialized = False
    self._ik_counter = 0

  def _contact_normal_force(self) -> torch.Tensor:
    """Sum positive local normal forces for active pad x target-key constraints."""
    sim = self._env.sim
    with wp.ScopedDevice(sim.wp_device):
      mjwarp.contact_force(sim.wp_model, sim.wp_data, self._contact_ids_wp, False, self._contact_wrench_wp)
    g0, g1 = self._contact_geom.unbind(1)
    pad, key = self._pad_geom, self._key_geom
    pair = ((g0 == pad) & (g1 == key)) | ((g1 == pad) & (g0 == key))
    valid = (self._contact_ids < self._contact_count[0]) & (self._contact_efc[:, 0] >= 0) & pair
    world = self._contact_world.long().clamp(0, self.num_envs - 1)
    normal = torch.where(valid, self._contact_wrench[:, 0].clamp_min(0), 0.)
    self._normal_force.zero_().scatter_add_(0, world, normal)
    return self._normal_force

  def apply_actions(self) -> None:
    if not self._initialized:
      self._lazy_init()
    cfg = self.cfg
    data = self._env.sim.data
    B = self.num_envs
    dt = float(self._env.physics_dt)
    qdes = self._policy_qdes
    press_frac = _smooth(qdes / 0.02)
    gap = 0.006 * (1 - press_frac) + 0.00015 * press_frac
    rot = _ry(qdes) @ self._rot0  # [B,3,3]

    qpos = data.qpos
    qvel = data.qvel
    q_key = qpos[:, self._key_q]
    qvel_key = qvel[:, self._key_d]
    active = qdes > 0.02
    self._z_integral[:] = torch.where(
      active,
      (self._z_integral - cfg.feedback * (qdes - q_key) * dt).clamp(-0.002, 0.002),
      self._z_integral * 0.95,
    )
    correction = self._z_integral + torch.where(active, cfg.key_damping * qvel_key, torch.zeros_like(qvel_key))

    angle = qdes[:, None]
    surface = self._surface_center + angle.cos() * self._surface_radial + angle.sin() * self._surface_tangent
    target = surface - torch.einsum("bij,bj->bi", rot, self._support)
    target[:, 2] = target[:, 2] + gap - cfg.depth + correction

    # IK desired pose.
    self._desired_pos[:] = target
    self._desired_quat[:] = quat_from_matrix(rot)

    # DLS IK (native GPU) at independent ik_frequency; qref held between solves.
    # Physics/force/impedance still run every substep (1 kHz). Counter is a Python
    # int so the cadence branch adds no GPU->CPU sync.
    q_arm = self._entity.data.joint_pos[:, self._joint_ids]
    do_ik = (self._ik_counter % self._ik_period == 0)
    self._ik_counter += 1
    if do_ik:
      qref = self._solve_reference_ik(target, self._desired_quat)
      self._qref[:] = qref
    else:
      qref = self._qref

    # Contact force feedback.
    normal_force = self._contact_normal_force()
    self._filtered_force += dt / (0.004 + dt) * (normal_force - self._filtered_force)
    force_phase = active  # cfg.normal_force>0 constant
    desired_force = 0.2 + (cfg.normal_force - 0.2) * press_frac

    # Impedance accel.
    freq = cfg.frequency
    accel = freq * freq * (qref - q_arm) - 2 * freq * self._entity.data.joint_vel[:, self._joint_ids]

    # Jacobian at fingertip for task-space impedance.
    self._point_torch[:] = data.site_xpos[:, self._site_global]
    with wp.ScopedDevice(self._env.sim.wp_device):
      mjwarp.jac(self._env.sim.wp_model, self._env.sim.wp_data,
                 self._imp_jacp_wp, self._imp_jacr_wp, self._point_wp, self._body_wp)
    jacp = self._imp_jacp  # [B,3,nv]
    jacr = self._imp_jacr
    jacp_arm = jacp[:, :, self._arm_d]  # [B,3,7]
    jacr_arm = jacr[:, :, self._arm_d]

    # Task-space impedance: computed unconditionally for all envs (no GPU->CPU
    # sync). force_phase selects task-space vs joint-space accel via torch.where.
    # Removing the per-substep bool(force_phase.any()) guard eliminates 2 device
    # syncs/substep (100/policy-step); GPU is launch-bound so extra batched compute
    # on inactive envs is cheaper than the sync. Semantics identical to CPU law.
    site_pos = data.site_xpos[:, self._site_global]
    site_mat = data.site_xmat[:, self._site_global].reshape(B, 3, 3)
    pos_err, rot_err = compute_pose_error(site_pos, quat_from_matrix(site_mat), target, quat_from_matrix(rot))
    vel_p = torch.einsum("bti,bi->bt", jacp, qvel)
    vel_r = torch.einsum("bti,bi->bt", jacr, qvel)
    cart_accel = torch.zeros(B, 6, device=self.device)
    cart_accel[:, :3] = freq * freq * pos_err - 2 * freq * vel_p
    cart_accel[:, 3:] = freq * freq * rot_err - 2 * freq * vel_r
    cart_accel[:, 2] = -cfg.force_gain * (desired_force - self._filtered_force) - cfg.force_damping * vel_p[:, 2]
    # jac = [jacp_arm; jacr_arm] [B,6,7]; accel = jac.T @ solve(jac jac.T + lam I, cart_accel)
    jac = torch.cat([jacp_arm, jacr_arm], dim=1)  # [B,6,7] (task x joint)
    JJt = torch.einsum("btj,buj->btu", jac, jac)  # [B,6,6] = J J^T
    JJt.diagonal(dim1=-2, dim2=-1).add_(1e-7)
    sol = torch.linalg.solve(JJt, cart_accel)  # [B,6]
    accel_task = torch.einsum("btj,bt->bj", jac, sol)  # [B,7] = J^T sol
    accel = torch.where(force_phase.unsqueeze(-1), accel_task, accel)

    # torque = M @ accel + qfrc_bias - qfrc_passive  (arm rows).
    self._accel_full.zero_()
    self._accel_full[:, self._arm_d] = accel
    with wp.ScopedDevice(self._env.sim.wp_device):
      mjwarp.mul_m(self._env.sim.wp_model, self._env.sim.wp_data,
                   self._Maccel_wp, self._accel_full_wp)
    torque = self._Maccel[:, self._arm_d] + data.qfrc_bias[:, self._arm_d] - data.qfrc_passive[:, self._arm_d]
    ff = torch.zeros(B, 3, device=self.device)
    ff[:, 2] = desired_force
    torque = torque - torch.where(force_phase.unsqueeze(-1), torch.einsum("bti,bt->bi", jacp_arm, ff), torch.zeros_like(torque))

    # torque -> position-servo ctrl.
    ctrl = (torque - self._bias0 - self._bias1 * q_arm - self._bias2 * self._entity.data.joint_vel[:, self._joint_ids]) / self._gain
    ctrl = ctrl.clamp(self._limit[:, :, 0], self._limit[:, :, 1])
    self._entity.set_joint_position_target(ctrl, joint_ids=self._joint_ids)
    # Hold hand fingers + left arm/hand at home posture.
    self._entity.set_joint_position_target(self._hold_pos, joint_ids=self._hold_joint_ids)
    self._prev_ref[:] = qref