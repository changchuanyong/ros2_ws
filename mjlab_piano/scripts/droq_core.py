"""PyTorch port of this workspace's validated RoboPianist SAC/DroQ update.

Reference: experiments/robopianist_rl/{sac,networks,distributions}.py (MIT).
Keep normalized actions for Q and log-probability; only the env sees radians.
"""
from copy import deepcopy
import math

import torch
from torch import nn
from torch.nn import functional as F

HIDDEN = (256, 256, 256)
DROPOUT = 0.01
LEARNING_RATE = 3e-4
TAU = 0.005
GAMMA = 0.8


def to_qdes(action, qmax):
  return (action + 1) * (qmax / 2)


def mlp(inputs, hidden, dropout=0.):
  layers = []
  for width in hidden:
    layers.append(nn.Linear(inputs, width))
    if dropout:
      layers.extend((nn.Dropout(dropout), nn.LayerNorm(width, eps=1e-6)))
    layers.append(nn.GELU(approximate="tanh"))
    inputs = width
  return nn.Sequential(*layers)


def initialize(module):
  for layer in module.modules():
    if isinstance(layer, nn.Linear):
      nn.init.xavier_uniform_(layer.weight)
      nn.init.zeros_(layer.bias)


class Actor(nn.Module):
  def __init__(self, obs_dim, act_dim, hidden=HIDDEN):
    super().__init__()
    self.base = mlp(obs_dim, hidden)
    self.mean = nn.Linear(hidden[-1], act_dim)
    self.log_std = nn.Linear(hidden[-1], act_dim)
    initialize(self)

  def forward(self, obs, deterministic=False):
    feature = self.base(obs)
    mean = self.mean(feature)
    if deterministic:
      return mean.tanh(), None
    log_std = self.log_std(feature).clamp(-20, 2)
    noise = torch.randn_like(mean)
    pre = mean + noise * log_std.exp()
    log_normal = -0.5 * (noise.square() + math.log(2 * math.pi)) - log_std
    log_jac = 2 * (math.log(2) - pre - F.softplus(-2 * pre))
    return pre.tanh(), (log_normal - log_jac).sum(-1)


class Critics(nn.Module):
  def __init__(self, obs_dim, act_dim, hidden):
    super().__init__()
    self.qs = nn.ModuleList(nn.Sequential(mlp(obs_dim + act_dim, hidden, DROPOUT),
                                         nn.Linear(hidden[-1], 1)) for _ in range(2))
    initialize(self)

  def forward(self, obs, action):
    x = torch.cat((obs, action), dim=-1)
    return torch.stack([q(x).squeeze(-1) for q in self.qs])


class Replay:
  def __init__(self, capacity, obs_dim, act_dim, device):
    self.slots = tuple(torch.zeros((capacity, *shape), device=device) for shape in
                       ((obs_dim,), (act_dim,), (), (obs_dim,), (), ()))
    self.capacity = capacity
    self.pos = self.size = 0

  def add(self, obs, action, reward, next_obs, terminated, timeout):
    # Replay owns the pre-reset observations; both boundary flags are preserved.
    count = obs.shape[0]
    if count > self.capacity:
      raise ValueError("Batch exceeds replay capacity")
    ids = (torch.arange(count, device=obs.device) + self.pos) % self.capacity
    for field, value in zip(self.slots, (obs, action, reward, next_obs, terminated, timeout)):
      field.index_copy_(0, ids, value.to(field.dtype))
    self.pos = (self.pos + count) % self.capacity
    self.size = min(self.size + count, self.capacity)

  def sample(self, count):
    ids = torch.randint(self.size, (count,), device=self.slots[0].device)
    return tuple(field[ids] for field in self.slots)

  def state_dict(self):
    return {"pos": self.pos, "size": self.size, "slots": [t[:self.size] for t in self.slots]}

  def load_state_dict(self, state):
    self.pos, self.size = state["pos"], state["size"]
    if self.size > self.capacity or self.pos >= self.capacity:
      raise ValueError("Replay capacity differs from checkpoint")
    for dest, src in zip(self.slots, state["slots"]):
      dest[:self.size].copy_(src)


def bellman_target(reward, terminated, timeout, soft_next_q):
  # This fixed-length scored MIDI episode is finite horizon (as in the CPU
  # baseline's score-complete discount=0), not a time-limit on a continuing task.
  return reward + GAMMA * (1 - torch.maximum(terminated, timeout)) * soft_next_q


class DroQ:
  def __init__(self, obs_dim, act_dim, device, hidden=HIDDEN):
    self.actor = Actor(obs_dim, act_dim, hidden).to(device)
    self.critic = Critics(obs_dim, act_dim, hidden).to(device)
    # Keep dropout active for targets, live Q and actor update as in the CPU code.
    self.target = deepcopy(self.critic).requires_grad_(False)
    self.log_alpha = nn.Parameter(torch.zeros((), device=device))
    self.target_entropy = -0.5 * act_dim
    params = (self.actor.parameters(), self.critic.parameters(), [self.log_alpha])
    self.optim = tuple(torch.optim.Adam(p, lr=LEARNING_RATE) for p in params)

  def update(self, batch):
    obs, action, reward, next_obs, terminated, timeout = batch
    alpha = self.log_alpha.exp().detach()
    actor_opt, critic_opt, alpha_opt = self.optim
    with torch.no_grad():
      next_action, next_lp = self.actor(next_obs)
      next_q = self.target(next_obs, next_action).min(dim=0).values
      target = bellman_target(reward, terminated, timeout, next_q - alpha * next_lp)
    critic_loss = (self.critic(obs, action) - target).square().mean()
    critic_opt.zero_grad(set_to_none=True)
    critic_loss.backward()
    critic_opt.step()
    with torch.no_grad():
      for dst, src in zip(self.target.parameters(), self.critic.parameters()):
        dst.lerp_(src, TAU)
    self.critic.requires_grad_(False)
    pi, lp = self.actor(obs)
    actor_loss = (alpha * lp - self.critic(obs, pi).mean(dim=0)).mean()
    actor_opt.zero_grad(set_to_none=True)
    actor_loss.backward()
    actor_opt.step()
    self.critic.requires_grad_(True)
    alpha_loss = self.log_alpha.exp() * (-lp.detach().mean() - self.target_entropy)
    alpha_opt.zero_grad(set_to_none=True)
    alpha_loss.backward()
    alpha_opt.step()
    return torch.stack((critic_loss.detach(), actor_loss.detach(), alpha))

  def state_dict(self):
    return {"actor": self.actor.state_dict(), "critic": self.critic.state_dict(),
            "target": self.target.state_dict(), "log_alpha": self.log_alpha.detach(),
            "optim": [opt.state_dict() for opt in self.optim]}

  def load_state_dict(self, state):
    for name in ("actor", "critic", "target"):
      getattr(self, name).load_state_dict(state[name])
    with torch.no_grad():
      self.log_alpha.copy_(state["log_alpha"])
    for opt, values in zip(self.optim, state["optim"]):
      opt.load_state_dict(values)
