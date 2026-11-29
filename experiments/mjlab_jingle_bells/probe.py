"""Measure playable right-hand transitions through the real four-slot mjlab env."""

import argparse
from dataclasses import dataclass, fields, replace
from hashlib import sha256
from itertools import product
import json
import math
from pathlib import Path
import sys


HERE = Path(__file__).resolve().parent
DT = 0.05
SUBSTEP = 0.001
FROZEN_SCORE = "924ccca9bedbf3677234e26c559402c1ee91d8a23b0c34949d892fe647e7b78c"


@dataclass(frozen=True)
class Trial:
    notes: tuple
    attack_s: float
    release_s: float
    travel_s: float
    lift_m: float
    depth: float = 0.06
    shaped: bool = False
    pose: tuple = ()
    release_depth: float = .064
    note_attack: tuple = ()
    note_depth: tuple = ()
    note_release: tuple = ()
    note_release_depth: tuple = ()
    attack_floor: float = 0.
    release_follow: float = .013873402
    approach_depth: float = 0.
    note_travel: tuple = ()
    note_attack_floor: tuple = ()
    tail_lift_m: float = 0.

    @property
    def pair(self):
        return tuple(note[0] for note in self.notes)


def shortest_pairs(notes):
    shortest = {}
    for left, right in zip(notes, notes[1:]):
        pair = (left[0], right[0])
        gap = right[1] - left[2]
        if pair not in shortest or gap < shortest[pair][0] - 1e-7:
            # Translate by whole 20 Hz steps, preserving grid phase from the score.
            origin = math.floor((left[1] - 0.5 + 1e-8) / DT) * DT
            shortest[pair] = (gap, tuple((m, on - origin, off - origin) for m, on, off in (left, right)))
    return tuple(value[1] for value in shortest.values())


def rule_actions(trials, nsteps, device):
    import numpy as np
    import torch

    commands = torch.zeros((nsteps, len(trials), 4), device=device)
    if any(t.shaped for t in trials):
        with np.load(Path.home() / "mjlab_droq_t0069/cpu_full/cpu_trace.npz") as data:
            base = torch.as_tensor(data["qdes"], device=device, dtype=torch.float32)
    for i, trial in enumerate(trials):
        if trial.shaped:
            commands[:, i, 0] = base[0]
        for index, (_, on, off) in enumerate(trial.notes):
            attack = trial.note_attack[index] if trial.note_attack else trial.attack_s
            depth = trial.note_depth[index] if trial.note_depth else trial.depth
            first = max(0, round((on - attack) / DT))
            release_lead = trial.note_release[index] if trial.note_release else trial.release_s
            last = min(nsteps, round((off - release_lead) / DT))
            if last <= first:
                raise ValueError("Rule timing suppresses an entire note")
            if trial.shaped:
                attack_values = base[7:10]
                if index:
                    floor = trial.note_attack_floor[index] if trial.note_attack_floor else trial.attack_floor
                    attack_values = attack_values.clamp(min=floor, max=depth)
                commands[first:first+3, i, 0] = attack_values
                commands[first+3:last-1, i, 0] = depth
                release_depth = trial.note_release_depth[index] if trial.note_release_depth else trial.release_depth
                release = torch.minimum(base[[14, 16, 17, 18]],
                                        torch.as_tensor(min(depth, release_depth), device=device))
                release[1] = trial.release_follow
                commands[last-1:last+3, i, 0] = release
            else:
                commands[first:last, i, 0] = depth
    return commands


def make_env_cfg(trials, melody_cfg, duration):
    from jetson_replay import LockedLeftCfg
    import piano_env.piano_env_cfg as cfg_module
    from controller import MIDI

    cfg = cfg_module.make_piano_env_cfg(len(trials))
    cfg.episode_length_s = duration
    cfg.auto_reset = False
    base = cfg.actions["press"]
    items = {field.name: getattr(base, field.name) for field in fields(base) if field.init}
    pose = [{key: (tilt, x) for key, tilt, x in trial.pose} for trial in trials]
    width = max(len(trial.notes) for trial in trials)
    def times(trial):
        nominal = trial.note_travel or (trial.travel_s,) * len(trial.notes)
        return nominal + (trial.travel_s,) * (width - len(nominal))
    cfg.actions["press"] = melody_cfg(
        **items, scores=tuple(t.notes for t in trials), travel_times=tuple(times(t) for t in trials),
        lift_heights=tuple(t.lift_m for t in trials),
        pitch_by_key=tuple(tuple(row.get(key, (0., 0.))[0] for key in MIDI) for row in pose),
        x_by_key=tuple(tuple(row.get(key, (0., 0.))[1] for key in MIDI) for row in pose),
        approach_depths=tuple(t.approach_depth for t in trials),
        tail_lift_heights=tuple(t.tail_lift_m for t in trials))
    cfg.actions["left_locked"] = LockedLeftCfg(entity_name=base.entity_name)
    return cfg


def run_trials(trials, seed, output, melody_cfg, *, action=None):
    import numpy as np
    import torch
    import warp as wp
    import mujoco
    from mjlab.envs import ManagerBasedRlEnv
    from mjlab.managers.metrics_manager import MetricsTermCfg
    from eval_play import edges_for_env, key_table
    from run import write_json

    count = len(trials)
    duration = math.ceil((max(t.notes[-1][2] for t in trials) + .35) / DT) * DT
    nsteps = round(duration / DT)
    samples = nsteps * round(DT / SUBSTEP)
    cfg = make_env_cfg(trials, melody_cfg, duration)
    if action is not None:
        from train_phrase import configure_observations
        configure_observations(cfg)

    def capture(env):
        q = env.sim.data.qpos[:, keys["qadrs"]]
        world = contact_world.long().clamp(0, count - 1)
        target_key = p._target_geom[world]
        a, b = geoms.unbind(1)
        pad = p._pad_geom
        prior_geom = p._geoms[p._from_slot][world]
        match = lambda key: ((a == pad) & (b == key)) | ((b == pad) & (a == key))
        ok = match(target_key) | (p._moving[world] & match(prior_geom))
        active_contacts = (contact_ids < nacon[0]) & (efc[:, 0] >= 0)
        abnormal = active_contacts & ~ok & (dist < -0.0001)
        abnormal &= robot[a.long().clamp_min(0)] | robot[b.long().clamp_min(0)]
        for geom in (a, b):
            geom = geom.long().clamp_min(0)
            geom_hits.scatter_add_(0, world * geom_count + geom, (abnormal & robot[geom]).long())
        hit = self_zeros.clone().scatter_add_(0, world, abnormal.float())
        target_hit = self_zeros.clone().scatter_add_(0, world, (active_contacts & match(target_key)).float())
        arm = env.sim.data.qpos[:, p._arm_q]
        limits = (((arm < p._ik_limit[:, 0] - .0035) | (arm > p._ik_limit[:, 1] + .0035)).any(1)
                  | (q > key_upper + .015).any(1))
        idx = capture.index
        key_trace[idx] = q
        motion_trace[idx] = torch.stack((p._note.float(), p._moving.float(), p._policy_qdes,
                                         p._contact_normal_force(), target_hit, hit, limits.float(),
                                         env.sim.data.site_xpos[:, p._site_global, 1]), dim=1)
        capture.index += 1
        return self_zeros

    cfg.metrics["jingle_raw"] = MetricsTermCfg(func=capture, per_substep=True)
    env = ManagerBasedRlEnv(cfg=cfg, device="cuda:0")
    try:
        assert env.physics_dt == SUBSTEP and env.step_dt == DT and env.action_manager.action_term_dim == [1, 3]
        keys = key_table(env)
        p = env.action_manager.get_term("press")
        contact = env.sim.wp_data.contact
        geoms, dist, efc = map(wp.to_torch, (contact.geom, contact.dist, contact.efc_address))
        # Keep the zero-copy world view and convert each callback after physics updates it.
        contact_world = wp.to_torch(contact.worldid)
        nacon = wp.to_torch(env.sim.wp_data.nacon)
        contact_ids = torch.arange(len(geoms), device=env.device)
        names = json.loads((Path.home() / "mjlab_droq_t0069/cpu_full/contact_policy.json").read_text())["robot"]
        robot_names = {name.rsplit("/", 1)[-1] for name in names}
        m = env.sim.mj_model
        geom_count = m.ngeom
        scene_names = [mujoco.mj_id2name(m, mujoco.mjtObj.mjOBJ_GEOM, gid).rsplit("/", 1)[-1]
                       for gid in range(m.ngeom)]
        assert robot_names.issubset(scene_names)
        robot = torch.tensor([name in robot_names for name in scene_names], device=env.device)
        key_upper = torch.as_tensor(keys["limit"], device=env.device, dtype=torch.float32)
        key_trace = torch.empty((samples, count, len(keys["ids"])), device=env.device)
        motion_trace = torch.empty((samples, count, 8), device=env.device)
        self_zeros = torch.zeros(count, device=env.device)
        geom_hits = torch.zeros(count * geom_count, device=env.device, dtype=torch.long)
        capture.index = 0
        observations, _ = env.reset(seed=seed)
        commands = rule_actions(trials, nsteps, env.device) if action is None else None
        with torch.no_grad():
            for i in range(nsteps):
                command = commands[i] if commands is not None else action(observations)
                observations, _, terminated, timeout, _ = env.step(command)
                if bool(terminated.any()) or bool(timeout.any()) != (i == nsteps - 1):
                    raise RuntimeError(f"Unexpected episode boundary at step {i}")
                if (i + 1) % 10 == 0 or i + 1 == nsteps:
                    print(f"PHRASE_PROGRESS {i + 1}/{nsteps} steps, {count} worlds", flush=True)
        if capture.index != samples or not (bool(torch.isfinite(key_trace).all()) and bool(torch.isfinite(motion_trace).all())):
            raise RuntimeError("Incomplete or nonfinite raw trajectory")
        q_values, motion = key_trace.cpu().numpy(), motion_trace.cpu().numpy()
        geometry_counts = geom_hits.reshape(count, geom_count).cpu().numpy()
    finally:
        env.close()

    times = (np.arange(samples) + 1) * SUBSTEP
    rows = []
    for i, trial in enumerate(trials):
        edges = edges_for_env(q_values[:, i], times, keys)
        channels = motion[:, i]
        pad_forces = []
        for note, (pitch, on, off) in enumerate(trial.notes):
            window = (times >= on) & (times < off) & (channels[:, 0] == note)
            force = channels[window, 3]
            pad_forces.append(dict(mean=float(force.mean()) if len(force) else 0.,
                                   std=float(force.std()) if len(force) else 0.,
                                   peak=float(force.max()) if len(force) else 0.,
                                   contact_fraction=float(np.count_nonzero(channels[window, 4]) /
                                                          max(np.count_nonzero((times >= on) & (times < off)), 1))))
        abnormal_frames = int(np.count_nonzero(channels[:, 5]))
        limit_frames = int(np.count_nonzero(channels[:, 6]))
        rows.append(dict(notes=trial.notes, pair=trial.pair, trial=i, attack_s=trial.attack_s,
                         release_s=trial.release_s, travel_s=trial.travel_s, lift_m=trial.lift_m,
                         depth=trial.depth, shaped=trial.shaped, pose=trial.pose,
                         release_depth=trial.release_depth,
                         note_attack=trial.note_attack, note_depth=trial.note_depth,
                         note_release=trial.note_release, attack_floor=trial.attack_floor,
                         note_attack_floor=trial.note_attack_floor,
                         note_release_depth=trial.note_release_depth,
                         release_follow=trial.release_follow, approach_depth=trial.approach_depth,
                         note_travel=trial.note_travel,
                         tail_lift_m=trial.tail_lift_m,
                         collision_geom_counts={scene_names[k]: int(v) for k, v in enumerate(geometry_counts[i]) if v},
                         edges=[(float(t) if math.isfinite(t) else None, edge, int(key)) for t, edge, key in edges],
                         safety=dict(collisions=abnormal_frames, strict_collisions=abnormal_frames,
                                     limits=limit_frames, raw_force=pad_forces)))
    write_json(output / "capture.json", dict(seed=seed, candidates=len(rows), rows=rows))
    np.savez_compressed(output / "trace.npz", time_s=times, key_q=q_values, motion=motion,
                        physical_keys=keys["ids"],
                        motion_columns=("note", "moving", "qdes", "pad_force", "pad_contact",
                                        "abnormal_contacts", "limits", "tip_y"))
    return rows


def full_phrase_trials(notes):
    pose = ((67, -5., 0.), (69, -5., 0.), (71, -5., 0.))
    # Reuse the clean per-key release and transit settings; only sample the
    # ambiguous attack phases that can land on alternate 50 ms boundaries.
    return [
        Trial(notes, .15, .022, .10, .009, shaped=True, pose=pose,
              note_attack=(.15, repeat, repeat, repeat, repeat, repeat, repeat, .125, far, a4, .175),
              note_depth=(.056,) * 7 + (.053360312, .052, .045, .056),
              note_release=(0., .020, .020, .020, .020, .020, .0, 0., .012, 0., -.020),
              note_release_depth=(.036,) * 8 + (.040, .036, .019),
              note_travel=(.10,) * 8 + (.085, .095, .10),
              attack_floor=floor, release_follow=.0198)
        for repeat, far, a4, floor in product((.15, .175), (.15, .175), (.125, .15), (0., .029))
    ]


def refined_phrase_trials(notes):
    base = full_phrase_trials(notes)[10]
    # Use the original score, with one earlier release for the sixth B4 and one
    # earlier press for D5. Sweep G4 attack and the final B4 hold separately.
    return [
        replace(base, note_attack=(.15,) + (.175,) * 6 + (.15, g_attack, .15, .175),
                note_release=(0., .020, .020, .020, .020, .070, 0., 0., .012, 0., -.020),
                note_attack_floor=(0.,) * 8 + (g_floor, 0., 0.),
                note_depth=(.056,) * 7 + (.053360312, .052, .045, b_depth),
                note_release_depth=(.036,) * 8 + (.040, .036, b_release))
        for (g_attack, g_floor), (b_depth, b_release) in product(
            ((.15, .039), (.15, .05), (.175, 0.), (.175, .029)),
            ((.056, .019), (.050, .026), (.045, .031)))
    ]


def tail_phrase_trials(notes):
    base = refined_phrase_trials(notes)[9]
    # Shift the start of the two-stage release one 20 Hz tick earlier, while
    # keeping the first stage above the inner loop's force-mode threshold.
    return [replace(base, tail_lift_m=height, release_follow=follow,
                    note_release=base.note_release[:-1] + (lead,),
                    note_release_depth=base.note_release_depth[:-1] + (depth,))
            for lead, height, depth, follow in product((.030,), (0., .027), (.021,),
                                                       (.015, .017, .018, .019))]


def configure_runtime(snapshot, framework):
    sys.path[:0] = [str(p) for p in (framework, framework / "deps", snapshot / "followup_16env",
                                      snapshot / "scripts", snapshot)]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--snapshot", type=Path, required=True)
    parser.add_argument("--framework", type=Path, required=True)
    parser.add_argument("--score", type=Path, default=HERE / "phrase.yaml")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--seed", type=int, default=101)
    parser.add_argument("--stage", choices=("pairs", "singles", "shaped-pairs", "align", "calibrated", "fine",
                                            "hard-pairs", "last-pair", "phrase", "refined-phrase", "tail-phrase"),
                        default="pairs")
    args = parser.parse_args()
    snapshot, framework = args.snapshot.resolve(), args.framework.resolve()
    configure_runtime(snapshot, framework)
    from schedule import Schedule
    from controller import MIDI, adapt_frozen_controller, make_controller
    from ab_early_press import gated_droq

    if sha256(args.score.read_bytes()).hexdigest() != FROZEN_SCORE:
        raise ValueError("Expected the frozen 11-note, 72 BPM listening score")
    schedule = Schedule(args.score)
    notes = tuple((note.midi, note.start, note.end) for note in schedule.notes)
    gated_droq.gate()
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=False)
    melody_cfg = make_controller(*adapt_frozen_controller(snapshot, output))
    if args.stage == "phrase":
        trials = full_phrase_trials(notes)
    elif args.stage == "refined-phrase":
        trials = refined_phrase_trials(notes)
    elif args.stage == "tail-phrase":
        trials = tail_phrase_trials(notes)
    elif args.stage == "singles":
        trials = [Trial(((72, .5, .755),), .15, 0., .18, .012, .053360312, True)]
        trials += [Trial(((pitch, .5, 1.0),), attack, release, .18, .012, depth, True)
                   for pitch, attack, release, depth in product(
                       MIDI, (.15, .20), (0., .05), (.043, .053360312))]
    elif args.stage == "align":
        trials = [Trial(((pitch, .5, 1.0),), .15 if pitch == 71 else .20, 0., .18, .012,
                        .056 if pitch == 71 else .045, True, ((pitch, tilt, shift),), release)
                   for pitch, tilt, shift, release in product(
                       (67, 69, 71), (0., -5., 5., -10., 10.), (0., .006), (.064, .025))]
    elif args.stage == "shaped-pairs":
        trials = [Trial(pair, attack, release, travel, .012, depth, True)
                  for pair, attack, release, travel, depth in product(
                      shortest_pairs(notes), (.15, .20), (0., .05), (.12, .18), (.043, .053360312))]
    elif args.stage in ("calibrated", "fine", "hard-pairs", "last-pair"):
        pose = ((67, -5., 0.), (69, -5., 0.), (71, -5., 0.))
        depths = {67: .045, 69: .045, 71: .056, 74: .053360312}
        trials = []
        if args.stage == "calibrated":
            trials = [Trial(((pitch, .5, 1.0),), attack, 0., .16, .012, depths[pitch], True, pose, .025)
                      for pitch, attack in product((67, 69, 71, 74), (.125, .15, .175))]
        for pair in shortest_pairs(notes):
            if args.stage == "last-pair":
                if tuple(note[0] for note in pair) != (74, 67):
                    continue
                trials.extend(Trial(
                    pair, .15, 0., travel, .009, shaped=True, pose=pose, release_depth=.036,
                    note_attack=(.15, .175), note_depth=(depths[74], depth), note_release=(0., .012),
                    note_release_depth=(.036, tail), attack_floor=floor, release_follow=.0198)
                    for travel, depth, tail, floor in product(
                        (.085, .095, .105), (.046, .049, .052), (.040, .046), (0., .029)))
                continue
            if args.stage == "hard-pairs":
                first_key, second_key = pair[0][0], pair[1][0]
                if (first_key, second_key) not in ((74, 67), (67, 69)):
                    continue
                first = .175 if first_key == 67 else .15
                first_off = .018 if first_key == 67 else 0.
                second_offs = (.012, .022) if second_key == 67 else (0.,)
                trials.extend(Trial(
                    pair, .15, 0., travel, .009, shaped=True, pose=pose, release_depth=.036,
                    note_attack=(first, second), note_depth=tuple(depths[n[0]] for n in pair),
                    note_release=(first_off, off), release_follow=.019, approach_depth=pre)
                    for second, off, travel, pre in product((.10, .125, .15, .175), second_offs,
                                                           (.075, .095, .115), (0., .018)))
                continue
            if args.stage == "fine":
                first_key, second_key = pair[0][0], pair[1][0]
                first = .175 if first_key == 67 else .15
                second = .175 if second_key == 71 else .125
                earlier_off = .018 if first_key == 67 else 0.
                later_off = -.018 if first_key in (69, 71) and first_key != second_key else earlier_off
                first_releases = tuple(sorted({earlier_off, later_off}))
                second_releases = (0., .020) if second_key != 71 or first_key == second_key else (0., -.020)
                moves = (.12,) if first_key == second_key else (.10, .12)
                floors = (0.,) if first_key == second_key else (0., .043)
                trials.extend(
                    Trial(pair, .15, 0., travel, .009, shaped=True, pose=pose,
                          release_depth=tail, note_attack=(first, second),
                          note_depth=tuple(depths[note[0]] for note in pair),
                          note_release=(off1, off2), attack_floor=floor, release_follow=.019)
                    for off1, off2, travel, floor, tail in product(
                        first_releases, second_releases, moves, floors, (.019, .036)))
                continue
            timings = ((.12, .009), (.16, .012), (.20, .016))
            if pair[0][0] == pair[1][0]:
                timings = timings[1:2]
            trials.extend(Trial(pair, .15, 0., travel, lift, shaped=True, pose=pose, release_depth=.025,
                                note_attack=(first, second),
                                note_depth=tuple(depths[note[0]] for note in pair))
                          for first, second, (travel, lift) in product(
                              (.125, .15), (.125, .175, .225), timings))
    else:
        trials = [Trial(notes=pair, attack_s=attack, release_s=.022, travel_s=travel, lift_m=lift)
                  for pair, attack, (travel, lift) in product(shortest_pairs(notes), (.020, .043, .067, .088),
                                                              ((.18, .012), (.23, .018)))]
    run_trials(trials, args.seed, output, melody_cfg)
    print(f"PHRASE_CAPTURED {len(trials)} cases", flush=True)


if __name__ == "__main__":
    sys.exit(main())
