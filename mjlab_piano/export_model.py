"""Export the validated piano+RM75+L20 MJCF model (with assets) from the CPU
RoboPianist env for use in mjlab. Run in conda env robopianist-rm75."""
import os
os.environ.setdefault('MUJOCO_GL', 'egl')
import sys
import json
from pathlib import Path
import numpy as np
sys.path.insert(0, '/home/dianjinglab/rm75_contact_diagnosis_20261113')
sys.path.insert(0, '/home/dianjinglab/rm75_contact_feedback_20261113/hierarchical_droq')
from dm_control import mjcf
from note_seq.protobuf import music_pb2
from probe_contact import RM75MidiFile
from hierarchical_env import HierarchicalPianoTask

OLD = Path('/home/dianjinglab/rm75_contact_diagnosis_20261113')
init = np.asarray(json.loads((OLD / 'wrist_mesh/candidates.json').read_text())[3]['initial_action'])
seq = music_pb2.NoteSequence(total_time=1.0)
seq.notes.add(pitch=72, velocity=80, start_time=.5, end_time=.8, part=1)
task = HierarchicalPianoTask(midi=RM75MidiFile(seq=seq, annotated=True),
    initial_action=init.tolist(), physics_timestep=.001, target_key=51)
task.piano.mjcf_model.default.geom.solref = (.004, 1.)
task.right_hand.mjcf_model.find('geom', 'right_collision_22').solref = (.004, 1.)

task.initialize_episode_mjcf(np.random.RandomState(0))
root = task.root_entity.mjcf_model
print('root tag:', root.tag, 'model:', getattr(root, 'model', None))
out = Path('/home/dianjinglab/mjlab_piano_assets')
out.mkdir(parents=True, exist_ok=True)
mjcf.export_with_assets(root, str(out))
print('EXPORTED to', out)
for p in sorted(out.rglob('*')):
    if p.is_file():
        print(' ', p.relative_to(out), p.stat().st_size)