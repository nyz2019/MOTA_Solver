# 《绯红编年史》独立辅助与求解模块设计说明（`scarlet/`）

本目录与仓库主线的通用静态魔塔求解器（`mota/`）**完全隔离**，专门用于开发针对《绯红编年史 ~ Chronicle of Scarlet ~》的只读上下文感知辅助程序与可插拔精确求解框架。

## 一、证据边界与合规约束

1. **严禁提交商业游戏本体与玩家存档**：游戏文件与用户存档仅存放于仓库外部目录，绝不纳入 Git 跟踪或推送至 GitHub。
2. **不解密、不注入、不猜测**：
   - 不对加密的 Godot PCK（`flags = 0x1`）或 `GDEC` 存档执行密钥提取或解密；
   - 不读写游戏进程内存或注入代码；
   - **未通过实测或用户确认的战斗公式、天赋/地图技能效果一律返回 `UNKNOWN`**，绝不用经典魔塔伤害公式或虚构“战中切武器”来填补。
3. **已实证特征**（来自明文配置、Godot 日志与 184 张存档预览图）：
   - **三层属性（`StatTriple`）**：角色面板区分 `effective`（有效显示值）、`base`（基础）与 `base_cap`（基础上限），且实证允许 `effective > base_cap` 或 `effective < base`。
   - **战前固定配装与天赋（`FixedLoadout`）**：武器、装备与天赋在进入战役/挑战模式前固定，不同天赋会影响 `Q/W/E` 地图技能行为，挑战模式不存在战中切换武器或技能。
   - **同格多事件与地图生命周期**：日志证实存在大量同格重叠事件警告及地图卸载/重载，因此每个位置支持 `0..n` 个带优先级与持久化状态的事件。
   - **四轴上下文门控（`ContextTracker`）**：区分进程会话、画面呈现、当前活动与进度锚点；在剧情、对话、菜单、转场、读档/重启或过期帧下严格禁止启动拆塔求解。

## 二、模块结构（与 `mota/` 完全解耦）

```text
scarlet/
  context.py        # 四轴上下文追踪器、Godot 白名单日志解析、Windows 只读进程探测与求解门控
  domain.py         # 证据对齐领域模型（StatTriple、FixedLoadout、同格多事件、不可变状态、PlanResult）
  rules.py          # 可插拔 RuleSet 接口、诚实占位 UnverifiedScarletRuleSet 与合成基准 ToyReferenceRuleSet
  scarlet_rules.py  # 通用灾厄模式战斗、血池回复与药水溢出规则
  cradle_rules.py   # 《王女摇篮》(C1-Relic) v4 源码验证规则插件（全 19 种敌人特性 + Q 血嗜斩 + 血点）
  solver.py         # 精确 Dijkstra 求解器、小世界穷举 Oracle、独立重放校验器与 HUD 观测校验
  rule_learner.py   # 受控观测数据拟合与留出集验证
  fast_hud.py       # 极速 HUD 模板解码与网格贴图扫描 / RoomGraphBuilder
  vision.py         # HUD 画面表面分类与 ROI 裁剪
  rust_bridge.py    # 可选 rust/scarlet_rs PyO3 加速桥接
  companion.py      # 受 ContextTracker 门控的本地 HTTP/JSON 实时辅助 Sidecar 与 CLI
  userdata.py       # 明文 Godot ConfigFile（Config/HandBook/Merit）与 motaSave*.png 只读索引
  overlay.html      # 本地交互面板
datasets/scarlet/   # 全量 44 战役（766 房间）与 8 类全量图鉴 JSON 数据库（详见 datasets/scarlet/README.md）
tests/
  test_scarlet.py
  test_scarlet_rust.py
```

## 三、快速运行

```bash
# 运行合成 toy-v1 精确求解自检
python3 -B -m scarlet.companion --toy-check

# 启动受上下文门控的本地 HTTP 辅助服务（默认端口 8766）
python3 -B -m scarlet.companion --serve --port 8766

# 运行完整隔离测试集
PYTHONPATH=. pytest tests/test_scarlet.py -v
```
