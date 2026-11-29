# 《铃儿响叮当》右手试听实验

`phrase.yaml` 固定 G 大调、72 BPM 的副歌起始 11 音。起音按编配拍点，非末音持键为时值的 60%，末音两拍。0.5 秒准备时间与原 C5 测试一致。当前实验使用四路 mjlab 接口、右食指和冻结 T-0070 内环，左手三个压键槽锁定。 [参考旋律](https://musictheoryprint.com/pdf/jingle-bells-notes-letter.pdf)

## 控制架构

```text
冻结乐谱（音高、指法、起音与松键时间） + 仿真观测（臂手状态、键角、指尖相对位置、力反馈）
    → DroQ actor（20 Hz，每 50 ms 输出一次目标）
    → env.step → IK、阻抗与力反馈内环、限位与安全保护（1 kHz）
    → Jetson 上的 mjlab / MuJoCo Warp → 被动键角（每 1 ms 记录一次）
    → 按下与松开边沿 → 逐音与安全报告 → 合格回放的 played_keys.mid
```

乐谱作为观察目标。最终策略负责按键、保持、松键、换位和时序，底层把策略输出的有界目标转成臂手运动。固定 B4 重弹实验只开放右手一个目标琴键角度 `qdes`，腕位固定，左手三槽锁定。四槽 `[right_0, left_0, left_1, left_2]` 是当前压键接口，项目文档中的 47 维是长期臂手位置目标接口。后续随课程开放臂手自由度。[四槽框架说明](../mjlab_droq_bimanual/README.md) · [项目长期主线](../../docs/piano_learning_mainline.md)

| 模块 | 用途与后续职责 |
| --- | --- |
| `phrase.yaml`、四槽框架 `schedule.py` | 保留冻结乐谱与槽位检查。下一轮用仿真时钟查询当前音和下一音，把音高、相对起止时间和实测键状态分别送入观测。该观测接口待实现。 |
| `direct_repeat_smoke.py` | 当前非残差策略入口。复用 `train_phrase.py` 的训练代码和 T-0074 actor，验证固定 B4 的两次按、持、放。开放跨键时再增加策略可控的臂手目标。 |
| `controller.py`、T-0070 冻结快照 | 复用底层控制及安全保护。`MelodyAction` 的规则选键和预定位仅供旧实验与诊断使用。 |
| `probe.py`、`train_phrase.py` 旧 11 音入口 | 分别用于规则物理对照和规则换键下的混合训练。保留历史复现用途。 |
| `score_capture.py` | 保留统一评分，从 1 ms 被动键边沿匹配乐谱，检查时序、误触、残留和安全条件，导出合格回放的 MIDI。 |

现有训练奖励按 1 ms 键位采样累计目标窗内正确按键、漏按、窗外按住和误触，并结合指尖相对位置与安全项。下一轮先只改观测并保留原奖励配方。若仍卡在按放时序，再根据实测边沿检查起音、松键和音长奖励。开放臂手换位后再评估动作平滑惩罚，验收始终采用原始键沿与安全门槛。

## 研发主线与已完成工作

| 阶段 | 实测进度 |
| --- | --- |
| 固定 C5 单音按、持、放 | T-0074 修复起音奖励后的 **30,056** actor 独立重载 **8/8**，起音、释放、音长误差分别为 `0 / +20 / +20 ms`。后续用这一档初始化。 |
| 四槽接口回归 | T-0075 真 `env.step` 右手 C5 和全零动作各 **8/8**，左槽拒绝未标定非零输入 **3/3**。左手实际弹奏待标定。 |
| 固定 B4 重弹 | 规则对照曾按原谱时序完成前两个 B4。DroQ 的最小重弹实验已完成训练与独立重载，结果 **0/4**，当前卡在这一关。 |
| 邻键、跨键与 11 音副歌 | 已有多键规则探针。48 次规则整句/尾部诊断中，有两次尾音无碰撞的候选仍因 G4 音长短 31 ms 超出容差。现有证据尚不足以确定尾音释放问题的来源。由策略控制的跨键和 11 音训练待开始，当前暂无合格试听 MIDI。 |
| 完整歌曲与扩展 | 先通过冻结的 11 音副歌开头，再冻结主歌、副歌和后续左手和弦谱。之后依次验证未见曲目、多指与和弦、双臂双手和真机。 |

### 当前卡点与下一步门槛

Jetson 重弹实验使用 8 env、UTD=1、4,096 transitions，共 3,584 次更新。独立进程以 seed 303 评估 4 个环境。首音目标 0.500 s，实测均为 0.257 s，早 243 ms。首音目标松键 1.000 s，实测 1.419–1.433 s，晚 419–433 ms。第二音均未匹配。四个环境均记录 C5 误触、尾部 B4 残留，每环境 54 异常碰撞帧和 67–68 限位违规帧。

四次回放中，旧观察游标都停在第一个音。该游标依赖实际松键及谱面时间边界。下一轮用仿真时钟推进乐谱前瞻，实测琴键状态单独输入策略。在相同谱面、物理配置和安全门槛下，用同一训练预算复验，独立重载达到 **至少 3/4 且四个环境均零安全违规** 后，再开放相邻键和跨键。跨键阶段优先实测 `D5 → G4` 的抬指、横移、接触与起音。时序判因同时对照 50 ms 策略输出和 1 ms 键沿。历史 CPU/GPU 同命令 C5 对照的起音差 1 ms、释放一致，该结果覆盖单音对照中的采样与边沿口径。

11 音验收使用独立重载的同一个 checkpoint，seed 101 和 202 各运行 4 个环境，按原速连续执行。每个环境逐音匹配实测键沿，起音、松键和音长各在 ±30 ms 内，误触、漏音、残留、异常碰撞和限位违规均为零，要求 **8/8**。连续验收期间由 actor 生成演奏目标，规则动作不介入，整段仅在开头初始化环境。

## 使用方法

本地先核对谱面或复核已归档报告。Jetson 上的当前策略入口见[非残差策略的最小重复音门](#非残差策略的最小重复音门)。规则和混合入口用于历史对照。输出目录须为新路径。

### 本地检查谱面

在仓库根目录运行。

```text
python -B -m unittest discover -s experiments/mjlab_jingle_bells -p test_phrase.py -v
python -B experiments/mjlab_droq_bimanual/run.py check-score --score experiments/mjlab_jingle_bells/phrase.yaml --output .validation/jingle-bells-score
```

### Jetson 规则探针（物理对照）

在 Jetson 激活已有的 `mjlab` 环境。准备 T-0070 冻结快照和已部署的 T-0075 框架及其 `deps`，并从实验脚本和 `phrase.yaml` 所在目录执行。

```bash
python -B -u probe.py --stage calibrated --snapshot "$HOME/mjlab_droq_t0070" \
  --framework "$HOME/mjlab_droq_bimanual_framework" --output calibrated_probe
```

`pairs` 测原始平顶按压，`singles` 测分段按放，`align` 隔离腕部俯仰与释放差异，`calibrated` 用逐键姿态重测五类换键。同一键对选最短谱面空档，并按 20 Hz 整数步平移，保留原控制栅格相位。冻结控制器在每次输出目录生成独立适配副本，原始快照通过 SHA256 核对。

取回 `capture.json` 和 `trace.npz` 后，用本地多音评估器完成验收：

```text
python -B experiments/mjlab_jingle_bells/score_capture.py calibrated_probe/capture.json calibrated_probe/report.json --trace calibrated_probe/trace.npz --evaluator .validation/droq-melody-eval
```

逐毫秒键角、法向力和异常接触来自真实仿真。报告列出释放、换位完成、首次接触和起音，可用于定位物理不达标的过渡。

### 旧 11 音规则回放与混合策略入口

在 Jetson 将探针的 `--stage` 改为 `phrase`，使用独立的 `--output rule_phrase`。带回 `capture.json` 和 `trace.npz` 后，用 `score_capture.py` 生成逐音报告。追加 `--midi rule_phrase/played_keys.mid` 可从通过全部逐音条件的一次连续回放导出 22 个实测按放事件。MIDI 以首次起音为零时刻，旁边的 `played_keys_edges.jsonl` 保留原始仿真时钟。

以下命令对应旧混合方案。`MelodyAction` 安排目标键与跨键移动，DroQ 输出压键目标。`train_phrase.py` 与 `probe.py` 放在一起。输出路径均须为新目录。

```bash
snapshot="$HOME/mjlab_droq_t0070"
framework="$HOME/mjlab_droq_bimanual_framework"
base="$snapshot/followup_16env/droq_onset_30k/run/droq_30056.pt"
python -B -u train_phrase.py train --snapshot "$snapshot" --framework "$framework" \
  --score phrase.yaml --checkpoint "$base" --output droq_train
for seed in 101 202; do
  python -B -u train_phrase.py evaluate --snapshot "$snapshot" --framework "$framework" \
    --score phrase.yaml --checkpoint droq_train/droq_phrase.pt --seed "$seed" \
    --output "droq_eval_$seed"
done
```

该命令配置 64 个并行环境、UTD=1、最多 20,480 条 `env.step()` 转移。每个评估种子在新进程重载 checkpoint 后连续执行 4 个世界，可用 `score_capture.py --require-all` 分别检查两个种子的键沿和安全指标。

## 非残差策略的最小重复音门

`direct_repeat_smoke.py` 训练并独立评估冻结谱前两个 B4。两音共用固定 B4 腕位，actor 直接输出按、持、放的目标。以下命令复现使用旧观察游标的实验版本。

在已激活 `mjlab` 环境的 Jetson 隔离副本中运行。保持 `direct_repeat_smoke.py`、`train_phrase.py`、`probe.py`、`controller.py` 和 `phrase.yaml` 同目录，并保留 `$framework/deps`。训练和评估分别创建输出目录。

```bash
snapshot="$HOME/mjlab_droq_t0070"
framework="$HOME/mjlab_droq_bimanual_framework"
base="$snapshot/followup_16env/droq_onset_30k/run/droq_30056.pt"
python -B -u direct_repeat_smoke.py train --snapshot "$snapshot" --framework "$framework" \
  --score phrase.yaml --checkpoint "$base" --output direct_repeat_train
python -B -u direct_repeat_smoke.py evaluate --snapshot "$snapshot" --framework "$framework" \
  --score phrase.yaml --checkpoint direct_repeat_train/droq_phrase.pt --seed 303 \
  --output direct_repeat_eval
```

只复现实测评估时，运行 `evaluate`，并将 `--checkpoint` 指向已归档的 `droq_phrase.pt`。将评估输出的 `capture.json`、`trace.npz` 和 `evaluation.json` 取回本地，在仓库根目录生成逐音报告。按 `passed_rollouts`、`total_rollouts` 和每个 `rows[].result.safety_pass` 检查课程门槛。评估器的默认退出码以键对是否通过为单位。

```text
python -B experiments/mjlab_jingle_bells/score_capture.py direct_repeat_eval/capture.json direct_repeat_eval/report.json --trace direct_repeat_eval/trace.npz --evaluator .validation/droq-melody-eval
```

本地归档在 `.validation/droq-jingle-bells-phrase/direct_repeat_smoke/`，Jetson 对应实验目录在 `~/mjlab_jingle_bells_phrase/direct_repeat_source/`。`report.json` 保存逐音和安全结果，`evaluation.json` 保存种子及评估配置，`trace.npz` 保存逐毫秒轨迹，`training.jsonl` 和 `config.json` 保存训练记录，`droq_phrase.pt` 为重弹检查点。其 SHA-256 为 `4600545df88551df12aecdefc194c709fac6ec4c419e8b0a47b03c3941b7e13a`。历史记录见协作台账 `C-20261129-04`。[协作台账](../../docs/ai_worklog.md)
