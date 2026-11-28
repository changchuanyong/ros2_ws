# T-0074 mjlab DroQ 单音起音修复

本实验复用 Jetson 上冻结的 T-0070 环境。右食指按放 MIDI 72，策略周期 50 ms，物理步长 1 ms。原 30,056 检查点在 537 ms 起音，26,408 检查点在 512 ms 起音。两个策略在 550 ms 均已压过阈值，而 500–550 ms 内分别有 14 和 39 个过阈子步。

只在这一策略步内按照过阈子步比例计算目标键的按键奖励。恢复 replay 时移除这一步的 1,008 条旧样本，保留其余 18,992 条。训练从 26,408 继续，固定 64 env、UTD=1，共增加 57 批、3,648 transitions。

## Jetson 复现

需要已配置的 `mjlab` Conda 环境和 T-0070 冻结快照 `~/mjlab_droq_t0070`。快照须包含冻结控制器、两档旧检查点、训练与评估入口及其场景资产。实验脚本会核对冻结检查点的哈希。以下命令以仓库根目录为起点，使用一个新的实验子目录。

```bash
experiment="$HOME/mjlab_droq_t0070/followup_16env/droq_onset_30k_repro"
mkdir -- "$experiment"
cp experiments/mjlab_droq_onset/{trace_onset.py,train_onset.py,train_core.py,run_experiment.sh} "$experiment/"
cd "$experiment"
source "$HOME/miniforge3/etc/profile.d/conda.sh"
conda activate mjlab
export PYTHONPATH="$PWD/..:$PWD/../scripts"
python -B -u trace_onset.py && printf '0\n' > trace_exit && bash run_experiment.sh
```

先复现旧策略的逐毫秒轨迹，再续训并保存 28,200 和 30,056 两档。新 30,056 由独立 Python 进程重载验收，若未达到 8/8，再评估 28,200。

## 验收记录

在 Jetson GPU 上，种子 101 和 202 各 4 个环境，共 **8/8** 通过原严格单音验收。起音、释放和音长误差分别为 **0、+20、+20 ms**，均在 ±30 ms 内。无漏音、误触、异常碰撞或限位违规，谱窗接触比例 100%。检查点和原始轨迹存于实验归档。 [逐环境评估报告](eval_30056.json)
