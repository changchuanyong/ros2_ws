"""Resume the frozen v2 run with 1 ms key occupancy in its first scored step."""

from hashlib import sha256
import json
from pathlib import Path
from types import SimpleNamespace
import sys

import torch
from mjlab.managers.metrics_manager import MetricsTermCfg

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from train_early_v2 import BASE, CFG_HASH, VERSION, cfg, gated_droq, kp
import train_core as trainer

ONSET_REWARD_VERSION = "passive_preload_plus_early_v2_onset_substeps"
BASELINE = HERE.parent / "early_v2_64env/droq_26408.pt"
BASELINE_HASH = "ddd89df7b2088324ca8bf74d77036775c85d57f81c46d6c97ee766a740674ea1"
ONSET_END_STEP = 11
SUBSTEPS = 50


class OnsetOccupancy:
    def __init__(self, base_reward):
        self.base_reward = base_reward
        self.pressed = None
        self.samples = 0

    def capture(self, env, key_qadr, threshold):
        over = env.sim.data.qpos[:, key_qadr] > threshold
        if self.pressed is None:
            self.pressed = torch.zeros_like(over, dtype=torch.float32)
            self.zero = torch.zeros_like(self.pressed)
        self.pressed.add_(over)
        self.samples += 1
        return self.zero

    def reward(self, env, **params):
        if self.samples != SUBSTEPS:
            raise RuntimeError(f"Expected {SUBSTEPS} fresh physical samples, got {self.samples}")
        endpoint = env.sim.data.qpos[:, params["key_qadr"]] > params["press_threshold"]
        delta = (self.pressed / SUBSTEPS - endpoint.float()) * (1 + params["w_miss"])
        result = kp(env, self.base_reward, **params) + torch.where(
            env.episode_length_buf == ONSET_END_STEP, delta, 0.0
        )
        self.pressed.zero_()
        self.samples = 0
        return result


def check_reward():
    # Paired onsets at 512 and 537 ms, a miss, and a key pressed for the full step.
    qpos = torch.zeros((4, 1))
    env = SimpleNamespace(sim=SimpleNamespace(data=SimpleNamespace(qpos=qpos)),
                          episode_length_buf=torch.full((4,), ONSET_END_STEP), step_dt=0.05)
    params = dict(key_qadr=0, onset=0.5, press_threshold=0.05, w_out=0.5, w_miss=2.0)
    base = lambda env, **p: (qpos[:, 0] > p["press_threshold"]).float() * 3 - 2
    reward = OnsetOccupancy(base)
    for episode in range(2):
        for step in (10, 11, 12, 16):
            env.episode_length_buf.fill_(step)
            for ms in range(1, 51):
                qpos[:, 0] = torch.tensor([0.1 * (ms >= 12), 0.1 * (ms >= 37), 0.0, 0.1])
                reward.capture(env, 0, 0.05)
            expected = kp(env, base, **params)
            if step == ONSET_END_STEP:
                expected = expected + torch.tensor([-33 / 50, -108 / 50, 0.0, 0.0])
            torch.testing.assert_close(reward.reward(env, **params), expected, rtol=0, atol=3e-7)
            assert reward.samples == 0 and not reward.pressed.any(), (episode, step)
    print("ONSET_REWARD_SELF_CHECK 8 paired step checks passed", flush=True)


def require_reproduced_trace():
    rows = json.loads((HERE / "onset_traces.json").read_text(encoding="utf-8"))
    prior = [r for r in rows if r["checkpoint"] == 26408]
    later = [r for r in rows if r["checkpoint"] == 30056]
    assert len(prior) == len(later) == 8 and all(row["endpoint_pressed"] for row in rows)
    assert min(r["pressed_substeps"] for r in prior) > max(r["pressed_substeps"] for r in later)
    print("ONSET_REWARD_TRACE", [r["pressed_substeps"] for r in prior],
          [r["pressed_substeps"] for r in later], flush=True)


class OnsetReplay(trainer.Replay):
    def load_state_dict(self, state):
        if state.get("reward_version") == ONSET_REWARD_VERSION:
            super().load_state_dict(state)
            return
        assert state.get("reward_version") == VERSION and state["size"] == self.capacity
        slots = state["slots"]
        # The full circular buffer starts at the oldest row (the next write position).
        size = state["size"]
        order = (torch.arange(size, device=slots[0].device) + state["pos"]) % size
        phase = slots[3][:, -2]
        assert slots[3].shape == (size, 21)
        end_step = ((phase * (0.755 - 0.5) + 0.5) / 0.05).round().to(torch.int64)
        keep = order[end_step[order] != ONSET_END_STEP]
        remaining = len(keep)
        assert 0 < remaining < size
        super().load_state_dict(dict(pos=remaining, size=remaining, slots=[slot[keep] for slot in slots]))
        assert self.pos == self.size == remaining
        print("ONSET_REPLAY", json.dumps(dict(before=size, dropped=size-remaining, after=remaining)),
              flush=True)

    def state_dict(self):
        return dict(super().state_dict(), reward_version=ONSET_REWARD_VERSION)


def main():
    check_reward()
    require_reproduced_trace()
    gated_droq.gate()
    assert sha256(BASELINE.read_bytes()).hexdigest() == BASELINE_HASH
    assert sha256((HERE.parent / "piano_env/piano_env_cfg.py").read_bytes()).hexdigest() == CFG_HASH
    assert Path(sys.argv[sys.argv.index("--resume") + 1]).resolve() == BASELINE

    cfg.TARGET_KEY = 51
    cfg.FINGERING = ((cfg.FINGERING[0][0], 51),)
    cfg.HOME_JSON = BASE / "home_posture_key51.json"
    original_cfg = cfg.make_piano_env_cfg

    def build(num_envs):
        outcome = original_cfg(num_envs)
        term = outcome.rewards["key_press"]
        params = term.params
        assert num_envs == 64 and outcome.decimation == SUBSTEPS and outcome.sim.mujoco.timestep == 0.001
        assert params["curriculum"] == "timed" and (params["onset"], params["end"]) == (0.5, 0.755)
        assert tuple(outcome.observations["actor"].terms) == (
            "arm_pos", "arm_vel", "key_state", "contact", "tip_to_key", "midi_phase", "last_action"
        )
        occupancy = OnsetOccupancy(term.func)
        # A plain callable shares its accumulator with the reward term when cfg is copied.
        def capture(env):
            return occupancy.capture(env, params["key_qadr"], params["press_threshold"])

        def reward(env, **kwargs):
            return occupancy.reward(env, **kwargs)

        assert "onset_occupancy" not in outcome.metrics
        outcome.metrics["onset_occupancy"] = MetricsTermCfg(func=capture, per_substep=True)
        term.func = reward
        return outcome

    trainer.Replay = OnsetReplay
    trainer.make_piano_env_cfg = build
    trainer.main()


if __name__ == "__main__":
    main()
