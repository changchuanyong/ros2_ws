"""Reward terms for the piano env (continuous-time, GPU batched).

Division of labour (curriculum stage 1 = single finger / single note, designed to
extend to multi-finger / dual-arm by growing the FINGERING task input):

- KP ``key_press_reward``: actual press + timing correctness. Continuous-time
  note-interval overlap credits an in-window press, penalizes a missed press
  (so idle never scores well), an out-of-window press (early press / late
  release) and a false press (any non-target key activated). The press threshold
  is aligned with the evaluator's RoboPianist activation (limit - 0.5 deg) so the
  rewarded onset matches the scored onset (no shallow-press caliber gap). A
  ``curriculum`` selector switches KP between stage 1 ``press_skill`` (sustained
  clean press credit, no timing penalty — builds the press-hold skill PPO could
  not discover from idle) and stage 2 ``timed`` (the Directive B continuous-time
  press + timing reward, default). FG/FA and the eval caliber are stage-invariant.
- FG ``fingering_guidance_reward``: guides each assigned fingertip toward its own
  target key. Mirrors the RoboPianist RM75 bounded distance shaping
  mean(1 / (1 + dist / scale)) to the key press point (top face + front offset),
  vectorized over the fingering map so adding fingers is config-only.
- FA ``collision_penalty`` + ``joint_limit_penalty``: safety. Normal fingertip
  contact is NOT penalized (the pad sensor feeds observations only); abnormal
  arm/link x key contact and joint-limit / key over-travel violations are.

SU (sustain) and EN (energy) are intentionally absent: no pedal task yet, and the
old action^2 term was not real energy and suppressed necessary press motion.
Rewards aggregate substep state at the policy step; per-env episode time uses
``episode_length_buf`` (reset to 0 on reset), never the global ``_sim_step_counter``.
"""
from __future__ import annotations

from typing import TYPE_CHECKING

import torch

if TYPE_CHECKING:
  from mjlab.envs import ManagerBasedRlEnv


def _episode_window(env: ManagerBasedRlEnv, onset: float, end: float) -> torch.Tensor:
  """Fraction of this policy step inside the note window [onset, end]. [B].

  episode_length_buf is incremented once per policy step BEFORE reward compute,
  so t_end is this step's episode-end time and t_start its beginning. Continuous
  overlap gives partial credit at the window boundaries (no 50 ms quantization).
  """
  dt = env.step_dt
  t_end = env.episode_length_buf.float() * dt
  t_start = t_end - dt
  overlap = (t_end.clamp(max=end) - t_start.clamp(min=onset)).clamp(min=0.0)
  return (overlap / max(dt, 1e-9)).clamp(max=1.0)


def key_press_reward(
  env: ManagerBasedRlEnv,
  key_qadr: int,
  press_threshold: float,
  onset: float = 0.5,
  end: float = 0.755,
  key_qadrs: tuple = (),
  key_thresholds: tuple = (),
  target_idx: int = 0,
  w_miss: float = 1.0,
  w_out: float = 1.0,
  w_false: float = 1.0,
  curriculum: str = "timed",
  w_press: float = 1.0,
) -> torch.Tensor:
  """KP: press correctness for the target note, with a curriculum stage selector. [B].

  ``curriculum="timed"`` (default, Directive B final stage) returns a signed
  continuous-time press + timing quantity (weight > 0 in the RewardManager):
    + target * pressed                 correct in-window press
    - w_miss * target * (1 - pressed)  missed press in window (idle-collapse guard)
    - w_out * (1 - target) * pressed   out-of-window press (early press / late release)
    - w_false * false_count            any non-target key activated (false press)

  ``curriculum="press_skill"`` (curriculum stage 1) builds the clean press-hold
  skill BEFORE timing is asked. Four PPO runs (v2-v5) showed on-policy PPO cannot
  discover a clean timed press from an idle init: exploratory presses are aggressive
  and mistimed, so the out-of-window + safety penalties make pressing net-negative
  and the mean collapses to idle. Stage 1 removes the timing window penalty and
  rewards a sustained target-key press (the DroQ-proven sustain credit, return 59.2
  > idle 57.1 on this exact hierarchical interface):
    + w_press * pressed                sustained clean press, anytime (discoverable)
    - w_false * false_count            keep the skill on the target key
  Idle KP is 0 (press is clearly better, no idle-collapse), and FG/FA are unchanged
  so the press must still be clean (no abnormal collision / gross over-travel).
  Release + timing are taught in stage 2 by switching back to "timed" from the
  stage-1 checkpoint. This is a reward curriculum, not an env redesign: the action
  space, 1 kHz inner loop, FINGERING map and eval caliber are all unchanged.

  ``press_threshold`` equals the evaluator activation (key limit - rad(0.5)) so a
  rewarded press is exactly a scored note-onset. ``key_qadrs``/``key_thresholds``
  enumerate every key for false-press detection; ``target_idx`` excludes the target.
  """
  q = env.sim.data.qpos[:, key_qadr]
  pressed = (q > press_threshold).float()
  if curriculum == "press_skill":
    reward = w_press * pressed
  else:
    target = _episode_window(env, onset, end)
    reward = target * pressed - w_miss * target * (1.0 - pressed) - w_out * (1.0 - target) * pressed
  if key_qadrs:
    qadrs = torch.as_tensor(key_qadrs, device=env.device, dtype=torch.long)
    thrs = torch.as_tensor(key_thresholds, device=env.device, dtype=q.dtype)
    active = (env.sim.data.qpos[:, qadrs] > thrs).float()
    active[:, target_idx] = 0.0  # the target key is scored by the press/timing terms above
    reward = reward - w_false * active.sum(-1)
  return reward


def fingering_guidance_reward(
  env: ManagerBasedRlEnv,
  site_ids: tuple,
  key_geom_ids: tuple,
  key_offsets: tuple,
  scale: float = 0.05,
) -> torch.Tensor:
  """FG: bounded approach guidance for each assigned finger -> its target key. [B].

  Mirrors RoboPianist RM75 distance shaping mean(1 / (1 + dist / scale)) (bounded,
  monotone, no Gaussian near-zero tail). The target is the key press point: geom
  center + front offset (0.35 * size_x) + top face (0.5 * size_z), passed as
  ``key_offsets``. Vectorized over F fingers; stage 1 has F=1, growing the
  FINGERING map extends to multi-finger without redesign.
  """
  sids = torch.as_tensor(site_ids, device=env.device, dtype=torch.long)
  gids = torch.as_tensor(key_geom_ids, device=env.device, dtype=torch.long)
  offsets = torch.as_tensor(key_offsets, device=env.device, dtype=env.sim.data.geom_xpos.dtype)
  tip = env.sim.data.site_xpos[:, sids, :]            # [B, F, 3]
  target = env.sim.data.geom_xpos[:, gids, :] + offsets  # [B, F, 3]
  dist = torch.norm(target - tip, dim=-1)             # [B, F]
  return (1.0 / (1.0 + dist / scale)).mean(-1)        # [B]


def collision_penalty(env: ManagerBasedRlEnv, sensor_name: str = "arm_key_contact") -> torch.Tensor:
  """FA: abnormal arm/link x key contact indicator (positive; weight < 0 penalizes). [B].

  Uses a sensor whose primary geoms EXCLUDE the fingertip pad, so a normal press
  (pad x key) is never penalized. Returns 1 when any abnormal contact is found.
  """
  sensor = env.scene.sensors.get(sensor_name)
  if sensor is None or sensor.data.found is None:
    return torch.zeros(env.num_envs, device=env.device)
  found = sensor.data.found.sum(-1)
  return (found > 0).float()


def joint_limit_penalty(
  env: ManagerBasedRlEnv,
  key_qadr: int,
  key_limit: float,
  arm_qadrs: tuple = (),
  arm_lower: tuple = (),
  arm_upper: tuple = (),
  key_tol: float = 0.015,
  arm_tol: float = 0.0035,
) -> torch.Tensor:
  """FA: joint-limit / key over-travel violation count (positive; weight < 0 penalizes). [B].

  Counts the target key driven GROSSLY past its upper travel limit (slamming) plus
  any arm joint outside its mechanical range. A normal full press bottoms the key
  out slightly past the nominal limit (mjwarp soft joint-limit solimp lets q settle
  ~0.004-0.008 rad past ``key_limit`` under press contact force), so ``key_tol`` is
  generous (~0.86 deg): a normal press (q up to ~limit+0.009) is NOT penalized, only
  pathological hammering beyond that is. Arm joints use a tight ``arm_tol`` (~0.2 deg)
  because the robot must stay inside its mechanical range. This honors "do not
  penalize normal press behavior" while keeping gross over-travel / arm-limit safety.
  """
  q = env.sim.data.qpos
  violations = (q[:, key_qadr] > key_limit + key_tol).float()
  if arm_qadrs:
    aq = torch.as_tensor(arm_qadrs, device=env.device, dtype=torch.long)
    lo = torch.as_tensor(arm_lower, device=env.device, dtype=q.dtype)
    hi = torch.as_tensor(arm_upper, device=env.device, dtype=q.dtype)
    arm_q = q[:, aq]
    violations = violations + ((arm_q > hi + arm_tol) | (arm_q < lo - arm_tol)).float().sum(-1)
  return violations