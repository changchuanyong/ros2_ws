# mjlab 钢琴环境架构设计

迁移目标：原生 Manager-based GPU 钢琴 RL 框架，复用 mjlab 原生组件，不改框架核心，不堆兼容层。
CPU 版（conda `robopianist-rm75`）保留为独立回归基线，新架构不依赖旧 env 运行。

## 1. 频率与步进（已验证 mjlab 原生循环）

`ManagerBasedRlEnv.step`（manager_based_rl_env.py:435-441）：

```
action_manager.process_action(action)        # 20 Hz 策略
for _ in range(decimation):                  # decimation=50
    action_manager.apply_action()            # 1 kHz 内环
    sim.step()                               # mjwarp.step, timestep=0.001
```

- `sim.mujoco.timestep=0.001`，`decimation=50` → 策略步 50 ms（20 Hz），内环 1 kHz。
- MIDI 时钟 = `env._sim_step_counter * 0.001`，1 ms 分辨率；物理子步记录按键/释放事件，策略步汇总奖励。
- IK 频率独立可配置（`ik_substeps`，默认每子步 1 次 DLS；力反馈/阻抗固定每子步 1 kHz）。

## 2. 模块布局

```
mjlab_piano/piano_env/
  __init__.py          # 注册 Mjlab-Piano-SingleNote 等任务
  piano_env_cfg.py     # ManagerBasedRlEnvCfg + RslRlOnPolicyRunnerCfg（原生 PPO）
  piano_action.py      # HierarchicalPianoAction(DifferentialIKAction)
  midi.py              # GPU 批量音符调度 + 时钟 + 目标键选择
  observations.py      # 观测项
  rewards.py           # 奖励项（按压/持续/释放/能量/碰撞）
  terminations.py      # time_out / 碰撞
  events.py            # 重置关节 / 随机音符
mjlab_piano/scripts/
  train.py             # 原生 PPO 训练入口
  throughput_train.py  # 真实训练吞吐测量
```

## 3. 场景与实体

- 模型：`export_model.py` 导出的 `stage.xml`（钢琴+RM75+L20，nq=146 nv=146 nu=56 nbody=159 ngeom=167，timestep=0.001，implicitfast）。
- `EntityCfg(spec_fn=...)`，`articulation=EntityArticulationInfoCfg(actuators=(XmlActuatorCfg(target_names_expr=臂7关节执行器),))`，保留 XML 位置伺服增益/偏置。
- 钢琴键为带弹簧的 hinge 关节；接触 solref 已标定（pad 与键均 0.004）。
- `SimulationCfg(mujoco=MujocoCfg(timestep=0.001, integrator="implicitfast"))`；`nconmax`/`njmax` 按真实接触峰值留裕量。

## 4. 分层动作项（核心）

`HierarchicalPianoAction` 继承 mjlab 原生 `DifferentialIKAction`（GPU 批量 DLS IK：`mjwarp.jac` + torch einsum/linalg.solve），复用其雅可比缓冲与 `compute_dq`，不改框架源码。

策略输出 1 维 `qdes`（按压深度，[0, angle_max]），内环复现 CPU 已验证控制律（hierarchical_env.py:114-181），全部 torch 批量 `[num_envs,...]`：

`process_actions`（20 Hz）：
- `policy_qdes = clip(action[:,0], 0, angle_max)`。
- 由 MIDI 调度选目标键（含 lookahead 预置），设 `_desired_pos/_desired_quat`。

`apply_actions`（1 kHz，逐子步）：
1. `t = step_counter*dt`；更新目标键（间隙预置）。
2. `press_frac=smooth(qdes/.02)`；`gap=.006*(1-press_frac)+.00015*press_frac`；`rot=Ry(qdes)@rot0`。
3. Z 积分反馈：`z_integral=clip(z_integral - feedback*(qdes-q_key)*dt, ±.002)`（qdes>.02），否则 `*.95`；`correction=z_integral+key_damping*qvel_key`。
4. 指尖目标 `target=key_surface(qdes) - rot@support + [0,0,gap-depth+correction]`。
5. 接触法向力：`mjwarp.contact_force` 批量取 pad×key 接触力；`filtered_force += dt/(.004+dt)*(F-filtered_force)`；`desired_force=.2+(normal_force-.2)*press_frac`；`force_phase = normal_force>0 & qdes>.02`。
6. IK：`compute_dq()`（原生 DLS）→ `qref`（限位裁剪）。
7. 阻抗：`accel=freq²*(qref-qpos)-2*freq*qvel`；force_phase 时 Z 向改 `-force_gain*(desired_force-filtered_force)-force_damping*vel_z`，经 `jac.T@solve(jac@jac.T+λI, cart_accel)`。
8. `torque = mul_m(M,accel)[arm] + qfrc_bias[arm] - qfrc_passive[arm]`；force_phase 减力前馈 `jacp.T@[0,0,desired_force]`。
9. `ctrl=(torque - bias0 - bias1*qpos - bias2*qvel)/gain`，裁剪限位 → `set_joint_effort_target`/写 ctrl。

GPU 字段已验证齐全：Data `qfrc_bias/qfrc_passive/contact/actuator_force/site_xpos/site_xmat/qpos/qvel/ctrl/geom_xpos/geom_xmat/time`；Model `actuator_gainprm/biasprm/jnt_qposadr/jnt_dofadr/geom_size`；函数 `jac/contact_force/factor_m/solve_m/mul_m/kinematics`。

无逐环境 Python 循环：所有状态为 `[num_envs,...]` 张量，接触力用掩码归约（非逐 env 遍历）。

## 5. MIDI 调度（GPU）

- 音符表 `[num_envs, max_notes, 3]`（onset, duration, key），常量张量驻 GPU。
- 目标键选择：当前活跃键（onset≤t<end）否则 lookahead 窗口内下一键（向量化比较，无 Python 循环）。
- 释放：末音符亚栅格释放（`note_end - release_delay_comp`，0.0196），键控门避免相邻键提前释放碰撞（T-0060 结论）。
- 课程：单指单音 → 相邻双音 → 跨键 → 多指（按真实按键/onset/释放/误触/碰撞晋级，非步数）。

## 6. 观测 / 奖励 / 终止

- 观测（actor/critic 组）：臂关节 pos/vel rel、指尖位姿、目标键状态、接触力、MIDI 相位、qdes。
- 奖励（策略步汇总子步事件）：连续时间按压（note 区间重叠分数）、持续、释放时序、能量、碰撞惩罚。复用 CPU 连续奖励定义（continuous_reward.py）。
- 终止：`time_out`（episode_length_s）；碰撞可选硬终止。

## 7. 训练

- 原生 `RslRlOnPolicyRunnerCfg` PPO（rsl_rl），不急于迁 DroQ，不维护两套框架。
- 先测真实训练吞吐（含学习器，GPU 零拷贝）对比 CPU 基线，再定投入力度。

## 8. 验收

- 真实钢琴批量吞吐（已测：Orin GPU 峰值 N=1024 ~18k 物理步/s；CPU 12 核 ~60k；完整训练吞吐待测）。
- 单指单音清洁按压：onset/释放 ±30 ms、零碰撞，对照 CPU 基线。
- 依次相邻双音、跨键、多指。
- 以实际训练吞吐 + 演奏效果为准，不放松物理/时序阈值。