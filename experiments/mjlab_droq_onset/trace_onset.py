"""Reproduce both frozen actors and measure first-interval key occupancy."""

from hashlib import sha256
import json
from pathlib import Path
import sys

import numpy as np
import torch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from eval_strict_checkpoint import Actor, ScoreTrace, gated_droq, to_qdes


def trace_actor(trace, checkpoint, sha, expected_on, expected_off, rows, arrays):
    if sha256(checkpoint.read_bytes()).hexdigest() != sha:
        raise ValueError(f"Unexpected checkpoint hash: {checkpoint}")
    data = torch.load(checkpoint, map_location="cuda:0", weights_only=True)
    actor = Actor(*data["shape"]).to("cuda:0").eval()
    actor.load_state_dict(data["learner"]["actor"])
    with torch.no_grad():
        torch.testing.assert_close(
            actor(data["probe_obs"], deterministic=True)[0], data["probe_action"], rtol=0, atol=0
        )
    params = trace.env.cfg.rewards["key_press"].params
    assert params["onset"] == 0.5 and trace.env.physics_dt == 0.001 and trace.env.step_dt == 0.05
    threshold = params["press_threshold"]
    for seed in (101, 202):
        actions = []

        def action(obs, _step):
            qdes = to_qdes(actor(obs, deterministic=True)[0], data["qmax"])
            actions.append(qdes.detach().clone())
            return qdes

        report = trace.run(action, seed, include_episodes=True)
        qdes = torch.stack(actions).cpu().numpy()[..., 0]
        force, strict_collisions, key_q = trace.post.cpu().numpy().transpose(2, 0, 1)
        contact = trace.target_contact.cpu().numpy()
        label = f"{data['counts']['transitions']}_{seed}"
        arrays.update({f"{label}_qdes": qdes, f"{label}_force": force,
                       f"{label}_contact": contact, f"{label}_key_q": key_q})
        for i, episode in enumerate(report["episodes"]):
            on = round(episode["observed_on"] * 1000)
            off = round(episode["observed_off"] * 1000)
            assert (on, off) == (expected_on, expected_off), (label, i, on, off)
            first_contact = int(np.flatnonzero(contact[:, i])[0]) + 1
            assert not np.any(strict_collisions[:, i]) and not episode["limit_frames"]
            row = dict(checkpoint=data["counts"]["transitions"], seed=seed, env=i,
                       first_contact_ms=first_contact, contact_to_edge_ms=on-first_contact,
                       onset_ms=on, release_ms=off, key_q_500=float(key_q[499, i]),
                       key_q_550=float(key_q[549, i]),
                       endpoint_pressed=bool(key_q[549, i] > threshold),
                       pressed_substeps=int(np.count_nonzero(key_q[500:550, i] > threshold)),
                       qdes_450=float(qdes[9, i]), qdes_500=float(qdes[10, i]))
            rows.append(row)
        print("ONSET_TRACE", label, json.dumps(rows[-4:]), flush=True)


def main():
    gated_droq.gate()
    rows, arrays = [], {}
    trace = ScoreTrace(4)
    try:
        trace_actor(trace, HERE.parent / "early_v2_64env/droq_26408.pt",
                    "ddd89df7b2088324ca8bf74d77036775c85d57f81c46d6c97ee766a740674ea1",
                    512, 776, rows, arrays)
        trace_actor(trace, HERE.parent / "early_v2_64env_30056/run/droq_30056.pt",
                    "539322406beebe93b4aa8a9b140502917ee7220a8c9f1d1a5328704889ff4c2a",
                    537, 775, rows, arrays)
    finally:
        trace.close()
    with (HERE / "onset_traces.npz").open("xb") as out:
        np.savez_compressed(out, **arrays)
    with (HERE / "onset_traces.json").open("x", encoding="utf-8") as out:
        json.dump(rows, out, indent=2, allow_nan=False)


if __name__ == "__main__":
    main()
