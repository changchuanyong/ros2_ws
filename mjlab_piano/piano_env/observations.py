"""Observation terms for the piano env (GPU batched)."""
from __future__ import annotations

from typing import TYPE_CHECKING

import torch

from mjlab.managers.scene_entity_config import SceneEntityCfg

if TYPE_CHECKING:
  from mjlab.envs import ManagerBasedRlEnv


def key_state(env: ManagerBasedRlEnv, key_qadr: int) -> torch.Tensor:
  """Target key joint angle. [B, 1]."""
  return env.sim.data.qpos[:, key_qadr:key_qadr + 1]


def contact_force_obs(env: ManagerBasedRlEnv, sensor_name: str = "pad_contact") -> torch.Tensor:
  """Net normal contact force pad x key. [B, 1]."""
  sensor = env.scene.sensors.get(sensor_name)
  if sensor is None or sensor.data.force is None:
    return torch.zeros(env.num_envs, 1, device=env.device)
  force = sensor.data.force
  normal = sensor.data.normal
  fn = (force * normal).sum(-1) if normal is not None else force[..., 2]
  return fn.sum(-1, keepdim=True).clamp(min=0.0)


def midi_phase(env: ManagerBasedRlEnv, onset: float = 0.5, end: float = 0.755) -> torch.Tensor:
  """Normalized note phase: time since onset / duration, clamped. [B, 1]."""
  # Per-env episode time (episode_length_buf resets to 0 on reset). The global
  # _sim_step_counter never resets, which would freeze phase at the clamp after ep 1.
  t = env.episode_length_buf.float() * env.step_dt
  phase = (t - onset) / max(end - onset, 1e-9)
  return phase.clamp(-1.0, 2.0).unsqueeze(-1)


def fingertip_to_key(env: ManagerBasedRlEnv, site_id: int, key_geom_id: int) -> torch.Tensor:
  """Fingertip site position minus key geom position. [B, 3]."""
  return env.sim.data.site_xpos[:, site_id] - env.sim.data.geom_xpos[:, key_geom_id]