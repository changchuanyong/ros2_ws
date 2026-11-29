# 双手 DroQ 钢琴框架

此阶段实现四槽乐谱调度，以及 Jetson 上真实的四维 `env.step` 回归。动作顺序为 `[right_0, left_0, left_1, left_2]`，单位是目标琴键角度（rad）。当前物理入口运行冻结的右手 C5 基线，左手保持准备姿态，三个左槽只接收零。左手多指标定接在此接口上。

乐谱使用 `piano_fingering/1`，每音显式填写手别与指法。调度按策略步的环境本地时间查找每个槽的当前音和下一音。音符使用半开区间 `[start, end)`；同一手指或物理键重叠会拒绝，容量之外的音也会拒绝。左手同起音按音高排序分配空闲槽，持键期间不改槽。

## 离线检查

在仓库根目录执行，输出目录应为新目录：

```text
python -B experiments/mjlab_droq_bimanual/run.py check-score --score experiments/mjlab_droq_bimanual/framework_phrase.yaml --output .validation/droq-bimanual-score
python -B -m unittest discover -s experiments/mjlab_droq_bimanual -p test_schedule.py -v
```

`schedule.json` 列出每个音的物理键、压键槽以及各边界的当前/下一音。该测试谱覆盖右手重弹和换键、左手三音并发，以及一手持键期间另一手换键。

## Jetson 物理回归

在现有 `mjlab` 环境、具有 T-0070 冻结快照和 T-0074 检查点的 Jetson 上，从仓库根目录运行：

```bash
snapshot="$HOME/mjlab_droq_t0070"
python -B -u experiments/mjlab_droq_bimanual/run.py replay \
  --score experiments/mjlab_droq_bimanual/right_c5.yaml \
  --snapshot "$snapshot" \
  --checkpoint "$snapshot/followup_16env/droq_onset_30k/run/droq_30056.pt" \
  --output .validation/droq-bimanual-replay
```

从独立目录运行时，`PYTHONPATH` 应能找到仓内的 `rm_mujoco.performance` 和 `rm_piano_player.midi_file`。直接从工作区运行会使用现有源码。

入口先独立重载冻结 actor，要求原严格判定 8/8，再验三个未标定左槽均能在推进物理前拒绝非零命令，并在种子 101、202 各四个环境走全零动作。结果见 `report.json` 和逐环境 `key_edges.json`。每个环境的 `played_keys.mid` 来自实际键边沿，首个边沿作为 MIDI 时间零点。原始仿真时间保存在边沿报告中。
