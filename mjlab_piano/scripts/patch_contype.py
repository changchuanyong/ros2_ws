"""One-shot surgical patch: revert key contype 1->0 in the REMOTE cfg _spec block.

The contype=1 override wrongly enabled ~3828 key-key pairs (mjwarp uses the same
symmetric filter as CPU, so contype=0/conaffinity=1 keys already contact the pad).
This replaces only the key contype block + comment, leaving the rest of the cfg
(including the validated no-ik_frequency signature) untouched.
"""
import pathlib

f = pathlib.Path.home() / "mjlab_piano/piano_env/piano_env_cfg.py"
s = f.read_text()
old = (
    "    # Key top geoms are visual-only (contype=0) in the export. CPU MuJoCo still\n"
    "    # contacts them via the symmetric contype/conaffinity rule, but mjwarp needs\n"
    "    # an active contype to generate physical pad-key contact. Make keys collidable.\n"
    '    if g.name.startswith("white_key_geom_") or g.name.startswith("black_key_geom_"):\n'
    "      g.contype = 1\n"
    "      g.conaffinity = 1\n"
)
new = (
    "    # Key top geoms are visual-only (contype=0, conaffinity=1) in the export, matching\n"
    "    # the CPU reference. mjwarp uses the SAME symmetric MuJoCo filter as CPU\n"
    "    # (io.py: (ct1&ca2)|(ct2&ca1)), so contype=0 keys still contact the pad/link3\n"
    "    # (contype=1) while key-key pairs stay disabled. Setting contype=1 here would\n"
    "    # wrongly enable ~3828 key-key pairs (adjacent black/white key boxes overlap at\n"
    "    # rest -> persistent spurious interpenetration). Keep contype=0 to match CPU.\n"
    '    if g.name.startswith("white_key_geom_") or g.name.startswith("black_key_geom_"):\n'
    "      g.contype = 0\n"
    "      g.conaffinity = 1\n"
)
n = s.count(old)
assert n == 1, f"expected 1 match, got {n}"
f.write_text(s.replace(old, new))
print("PATCHED_REMOTE_CONTYPE_0")