"""mjlab piano tasks (native Manager-based GPU piano RL)."""
from mjlab.tasks.registry import register_mjlab_task

from .piano_env_cfg import make_piano_env_cfg, piano_ppo_runner_cfg

register_mjlab_task(
  task_id="Mjlab-Piano-SingleNote",
  env_cfg=make_piano_env_cfg(num_envs=64),
  play_env_cfg=make_piano_env_cfg(num_envs=1),
  rl_cfg=piano_ppo_runner_cfg(),
)