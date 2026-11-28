"""GPU-batched MIDI note schedule and continuous-time press target.

Notes are a constant tensor [num_envs, max_notes, 3] = (onset, end, key). The
MIDI clock is env._sim_step_counter * physics_dt (1 ms resolution). Press target
fraction per policy step is the overlap of [t_start, t_end] with note intervals
(continuous_reward.py), avoiding double counting and out-of-window credit.
"""
from __future__ import annotations

import torch


def build_schedule(notes: list[tuple[float, float, int]], num_envs: int, device, max_notes: int = 8) -> torch.Tensor:
  """notes: list of (onset, duration, key). Returns [B, max_notes, 3] (onset, end, key)."""
  sched = torch.zeros(num_envs, max_notes, 3, device=device)
  for i, (on, dur, key) in enumerate(notes[:max_notes]):
    sched[:, i, 0] = on
    sched[:, i, 1] = on + dur
    sched[:, i, 2] = float(key)
  return sched


def note_target_fraction(sched: torch.Tensor, key: int, t_start: float, t_end: float) -> torch.Tensor:
  """Target press fraction for `key` over [t_start, t_end]. Shape [B]."""
  dt = max(t_end - t_start, 1e-9)
  on = sched[:, :, 0]; off = sched[:, :, 1]; k = sched[:, :, 2]
  is_key = (k == key).float()
  overlap = (torch.minimum(off, torch.tensor(t_end, device=sched.device))
             - torch.maximum(on, torch.tensor(t_start, device=sched.device))).clamp(min=0.0)
  frac = (overlap * is_key).sum(-1) / dt
  return frac.clamp(0.0, 1.0)


def episode_end(sched: torch.Tensor) -> torch.Tensor:
  """Latest note end per env. Shape [B]."""
  return sched[:, :, 1].max(dim=-1).values