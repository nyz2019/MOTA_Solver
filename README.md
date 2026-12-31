# MOTA Solver

面向固定数值魔塔（经典 RMXP / H5mota / LightQ）与现代大型魔塔（《绯红编年史 ~ Chronicle of Scarlet ~》）的统一分析、求解与实时战术辅助平台。

项目采用**双主线解耦架构**：
- **通用魔塔求解体系（`mota/` + `rust/mota_rs/`）**：将多种经典引擎作品统一转换为标准中间表示（IR / Dynamic IR v2），通过 Python 与 Rust（PyO3 + Rayon）双后端进行路线搜索，并以坐标级 Replay Oracle 逐帧验算。
- **《绯红编年史》实时战术辅助体系（`scarlet/` + `rust/scarlet_rs/` + `datasets/scarlet/`）**：针对 44 战役 / 766 房间、含天赋/装备/地图技能/血点/多阶段 Boss 的现代魔塔，结合全量静态数据库与实时存档状态感知，面向挑战模式、主线与支线提供**基于当前实时状态的最佳行动建议与量化理由**。

## 快速开始

需要 Python 3.10+（核心测试仅依赖标准库与 `pytest`；可选 Rust 工具链用于编译 `mota_rs` / `scarlet_rs` 加速扩展）。从仓库根目录运行：

```bash
# 运行全仓单元测试
python -m pytest -q

# 通用魔塔数据集与离线基准
python -B -m mota.datasets list
python -B -m mota.datasets build --offline
python -B -m mota.datasets benchmark --offline

# 启动《绯红编年史》零注入实时多路线顾问与桌面吸附侧边栏（需通过环境变量提供本地存档密钥）
# Windows PowerShell 一键启动：.\scripts\launch_scarlet_overlay.ps1
python -B -m scarlet.desktop_overlay --side right --port 8766
python -B -m scarlet.companion --serve --port 8766
```

首次构建外部玩家作品数据集时可运行 `python -B -m mota.datasets build` 下载固定版本源文件并校验 SHA-256（默认输出至 `datasets/local/trajectories.jsonl`）；单独验算某部作品可加 `--source mosaico` 或 `--source gaodebuchou`。

## 仓库目录

```text
mota/
  adapters/             已审计的 LightQ、RMXP 7630 与 H5mota (mota-js V2.8–V2.10) 适配器
  datasets/             玩家作品导入（ingest）、PCG 合成塔生成与基准评测
  ir.py                 静态地图、事件、商店、变异/比例/交易机制与 Replay Oracle
  dynamic_ir.py         动态机制 IR v2（开关 / 主动道具 / 灼域 / 罗盘 / 血池 / 技能冷却）
  static_solver.py      静态路线搜索（束搜索 / LNS / max_ad 攻防最大化 / 零买血优先 / 诊断）
  rust_core.py          Rust 核心引擎（mota_rs）Python 桥接层（无扩展时自动回退纯 Python）
  fast_kernel.py        可选 C99 战损热路径加速内核（_fast_kernel.c）
  neural_heuristic.py   纯 Python 学习型价值启发式（基于验算轨迹拟合）
  assistant.py          通用魔塔实时局部规划 / 临界点雷达 / 商店 What-If / HTTP Sidecar
  audit.py              制塔者审计工具（死锁 / 钥匙平衡 / 逃课路线检测）
  bench.py              MOTA-Bench 标准化跨套件评测入口
  corpus_screen.py      RMXP 语料三阶段筛选管线
  h5_screen.py          H5mota 作品静态筛选与阻塞归因
  batch_bench.py        S0 与 S1 商店专项批量基准入口
  simulator.py          原子动作模拟器与对照实现（exact.py）
scarlet/                《绯红编年史》独立规则、求解与实时伴随辅助模块（与 mota/ 解耦）
  live_save.py          纯 Python 只读 Godot 4 存档解析与残局对齐（零内存注入、密钥仅运行时注入）
  universal_rules.py    全挑战 C1–C6 & 主/支线通用图鉴战斗/装备/光环与地图危险预警引擎
  advisor.py            状态感知单步战术顾问、临界点雷达、门/Q 技能/换装 What-If 分析
  route_advisor.py      实时残局 Top-K 多步可行路线规划器（4 策略对比 + 独立回放校验）
  desktop_overlay.py    零依赖置顶桌面侧边栏（自动识别存档目录 + Windows 游戏窗口吸附）
  cradle_rules.py       《王女摇篮》(C1_Relic) v4 源码级验证规则（全 19 种特性 + Q 血嗜斩 + 血点）
  cradle_full_solver.py 《王女摇篮》全图求解器（43 房 / 214 经验怪 / 3 能力之种 / 三阶段 Boss）
  scarlet_rules.py      通用灾厄模式战斗、ATB 速度与血池规则
  rules.py / domain.py  可插拔 RuleSet 接口、三层属性（StatTriple）与固定配装领域模型
  context.py            四轴上下文门控（剧情/对话/菜单/转场/过期帧自动拦截）
  companion.py          本地 HTTP/JSON 实时辅助 Sidecar（/api/scarlet/live_advice, /api/scarlet/routes）
  userdata.py           明文 Godot ConfigFile 与存档快照索引读取
  fast_hud.py / vision.py 零 OCR 模板 HUD 解码、网格贴图扫描与 RoomGraphBuilder
  rust_bridge.py        隔离的 rust/scarlet_rs PyO3 加速桥接（含全量 C1 v4 特性原生支持）
  overlay.html          本地交互式辅助面板（含 Top-K 多步路线对比卡片）
scripts/
  launch_scarlet_overlay.ps1 Windows 一键启动脚本（无密钥落盘、安全输入口令）
rust/
  mota_rs/              通用魔塔 PyO3/Rust 核心引擎（Phase R1–R3：自适应 bitset、束搜索、确定性 Rayon 并行）
  scarlet_rs/           《绯红编年史》专用隔离 PyO3/Rust 加速引擎（全量 C1 v4 特性原生 parity）
datasets/
  README.md             玩家作品数据集来源清单与基准复现说明
  scarlet/              《绯红编年史》全量静态结构化数据库（44 战役 / 766 房间 / 8 类全量图鉴）
tools/
  h5mota_bridge.js      H5mota 网页实时辅助悬浮窗桥接脚本
  route_visualizer.html 零依赖交互式路线复盘可视化器
  bench_rust_core.py    Rust 与 Python 核心性能基准脚本
benchmarks/             历史回放与原生引擎验证驱动
docs/
  ROADMAP.md            长期演进架构与专题设计
  scarlet/              《绯红编年史》架构设计、路线核验报告与本地协作指南
  lightq/ / reports/    LightQ 研究文档与历次筛选/基准报告
tests/                  全仓单元测试、Rust/Python 一致性差分测试与集成测试
```

## 项目现状与已完成里程碑

### 1. 通用魔塔求解器与 Rust 核心（`mota/` + `rust/mota_rs/`）
- [x] **统一数据与基准体系**：覆盖 Mosaico、MagicTowerGame、Magic Tower Remake 2、星穹塔等原生对照与回放验算，支持 `ingest-local` 本地采集与 SHA-256 离线复现；实现 PCG 美学约束生成器（`pcg.py`）、制塔者审计工具（`audit.py`）、MOTA-Bench（`bench.py`）与可视化复盘器（`route_visualizer.html`）。
- [x] **Rust 核心引擎（Phase R1–R3）**：完成 `rust/mota_rs` 自适应位集、战斗/可达性/自由收集、完整 Rust 束搜索与启发式、以及确定性 Rayon 多线程并行与前缀救援；LightQ 提速 **42–46×**，RMXP 7630 S1 商店基准提升至 **36/47**。
- [x] **H5mota V2.10 / 24 层魔塔突破**：完成通用 V2.10 / 24F 适配（门控传送中继、敌人变异、特殊门、吸血与固定伤害特性），并在 Python/Rust 双端对齐 `max_ad` 攻防最大化模式、零买血优先剪枝（含伪装升级买血）、吸血叶子血瓶延迟与终端单向结算（24F 21F 达成 6796 HP / 6532 AD，24F 达成 6352 AD）。
- [x] **动态机制与原型能力**：完成 Dynamic IR v2 基座（`dynamic_ir.py`）、可选 C99 战损热路径（`fast_kernel.py`）、纯标准库学习型启发式（`neural_heuristic.py`）以及 H5mota 实时局部辅助 MVP（`assistant.py` + `h5mota_bridge.js`）。

### 2. 《绯红编年史》数据库、规则与求解基座（`scarlet/` + `datasets/scarlet/`）
- [x] **全量静态关卡与图鉴数据库**：完成全游戏 **44 个战役 / 766 个房间（0 解析错误）** 的结构化提取（6 挑战关 + 21 主线 + 16 支线 + 7 主城/枢纽），以及 8 类全量图鉴（842 敌人、365 技能、185 装备、88 天赋、138 道具、174+19 配方、18 商店、25 等级成长表），详阅 [`datasets/scarlet/README.md`](datasets/scarlet/README.md)。
- [x] **源码级规则库与全图求解器**：完成 `cradle_rules.py` v4（验证《王女摇篮》全部 19 种怪物特性、ATB 速度、Q 血嗜斩、血点与光环削血）与 `cradle_full_solver.py`（覆盖全房连通、214 只经验怪、3 颗能力之种与三阶段 Boss 机制），并输出历史路线核验报告（[`CRADLE_PLAN_VERIFICATION_REPORT.md`](docs/scarlet/CRADLE_PLAN_VERIFICATION_REPORT.md)）。
- [x] **隔离加速与伴随框架**：完成 `rust/scarlet_rs` PyO3 引擎（168–342× 加速）与 Windows CI 预编译、四轴上下文门控（`context.py`）、零 OCR 模板解码（`fast_hud.py`）及本地 HTTP Companion 服务（`companion.py` + `overlay.html`）。

---

## 下一阶段规划（Roadmap）

### 主线 A（核心重心）：《绯红编年史》实时状态感知与可解释战术顾问

目标并非只给玩家输出一条脆弱的“静态全图唯一最优路线”，而是构建**非侵入式、随游玩状态实时演进的战术辅助程序**：无论玩家处于**挑战模式（C1–C6）**还是**主线/支线**的任意中途状态，均能基于当前真实局势给出**最佳行动建议与清晰理由**。

#### A1. 实时状态感知层（只读存档流监听 + 画面兜底）
- [ ] **Godot 自动存档实时监听（Live Save Watcher）**：《绯红编年史》内置 50 槽环形自动存档（`autoSave*.save`）与手动存档（`motaSave*.save`），记录完整的当前房间、坐标、属性、背包、装备/天赋/技能与已清事件 JSON 状态。实现**只读、零内存注入**的本地存档监听与增量状态同步器；任何解密口令/路径均通过本地环境变量或未跟踪配置文件注入，**严禁将商业游戏资产、玩家存档或密钥提交至仓库**。
- [ ] **状态对齐与撤销同步**：将实时存档中的房间/事件 ID 直接映射至 `datasets/scarlet/` 静态拓扑，自动识别玩家读档、回退/撤销（Undo）与切图，并保留 `fast_hud.py` 零 OCR 画面识别作为无存档变更场景的兜底。

#### A2. 全模式通用规则引擎（挑战 C1–C6 + 主线/支线）
- [ ] **通用特性与数值引擎**：基于 `datasets/scarlet/codex/`（842 怪 / 365 技能 / 185 装备 / 88 天赋 / 174 配方 / 18 商店 / 25 等级），将 `cradle_rules.py` 的源码验证战斗模型泛化为覆盖全游戏的 `ScarletUniversalRuleSet`，支持装备词条汇总、天赋被动/地图技能（Q/W/E）效果与全量怪物特性。
- [ ] **挑战模式全覆盖（C1–C6）**：按优先级逐步补齐 C2《我心破碎》、C3《绯染灾变》、C4《铭刻过去之钟》、C5《禁忌的游戏》、C6《赤红潜行者》的专属机制与初始条件校验。
- [ ] **主线/支线动态系统建模**：支持商店购买、装备合成/切换、天赋加点与跨章节资源管理，适配主线/支线高自由度探索场景。

#### A3. 可解释战术顾问引擎（State-Aware Tactical Advisor）
- [ ] **Top-K 候选建议与量化理由**：以玩家当前实时状态为起点，在亚秒–数秒预算内（借助 `scarlet_rs` 增量局部搜索）输出前 3–5 个推荐行动方案，并为每项建议附带结构化理由（例如：`净血量收益`、`触发升级/属性阈值`、`解锁新区域/关键钥匙`、`规避后续死锁`）。
- [ ] **临界点与减回合雷达**：扫描当前可达与次近邻区域，自动列出“再提升 1–5 点攻/防/速或升至下一级即可大幅降损”的高价值怪物与对应属性缺口。
- [ ] **What-If 决策与构筑分析**：
  - 门/钥匙/血点使用评估（现在开门 vs 留钥匙的净收益与死锁预警）；
  - 地图技能（如 Q 血嗜斩）与消耗品/能力之种的最佳施放与留存时机；
  - 主线/支线下的**装备切换、配方合成、商店购买与天赋加点**边际收益对比；
  - Boss 战前血线与阶段机制达标检查（提前提示距离安全击杀还差多少攻防/资源）。

#### A4. 实时伴随面板与交互体验（Companion Overlay）
- [ ] **自动刷新与理由卡片 UI**：升级 `scarlet/companion.py` 与 `scarlet/overlay.html`，实现存档变动自动推送（SSE/WebSocket 或轮询）、Top-K 建议理由卡片、临界点雷达表、当前房间可视化高亮与一键对比 What-If 选项。

---

### 主线 B：通用魔塔引擎（H5mota / RMXP / 星穹塔 / Rust 核心）演进

- [ ] **H5mota 长尾与原生验证**：基于 `feat/h5-mota-24f` 成果，继续攻克经典 50 层与复杂脚本/远程商店塔，并接入 Node.js 原生引擎做跨引擎逐步回放对照。
- [ ] **RMXP S1 长尾攻克**：在当前 S1 36/47 的基础上，结合 [24 座未解魔塔审计](docs/reports/UNSOLVED_TOWERS_AUDIT.md)，攻克剩余 11 座高难塔（带变量副作用的暗墙、复杂钥匙/商店长程耦合与非标胜利谓词）。
- [ ] **Dynamic IR v2 对接《星穹塔》**：将 `dynamic_ir.py` 对接到《星穹塔》完整楼层适配器，逐项验证暗墙、灼域、罗盘与镜面跃迁的原生一致性。
- [ ] **学习引导搜索与跨平台 Rust CI**：将 `neural_heuristic.py` 扩展为基于压缩区域-事件图的价值/策略模型；补齐 `mota_rs` 与 `scarlet_rs` 的自动化构建、parity 差分测试与性能回归监控。

---

### 主线 C：工程规范与仓库边界

- **严格零商业资产与零密钥入库**：商业游戏本体、解包原始二进制资源、玩家手动存档及任何本地加密密钥仅存于仓库外部本地目录（通过环境变量注入），仓库内仅保留开源代码、结构化脱敏数据表与合成测试。
- **双主线隔离与测试守门**：保持 `mota/` 与 `scarlet/` 模块边界清晰；合入 `main` 前须通过 `python -m pytest -q` 全仓回归，涉及 Rust 核心改动时须在具备 Rust 工具链的环境或 CI 中核验 `cargo test` 与双端一致性测试。

---

## 分析本地 RMXP 语料

筛选和基准支持显式指定解包后的 RMXP 游戏目录（`--root` 或环境变量 `MOTA_LEGACY_CORPUS`），两套命令均可独立运行：

```bash
mkdir -p outputs
python -B -m mota.corpus_screen --root /path/to/towers --json outputs/catalog.json
python -B -m mota.batch_bench --root /path/to/towers --catalog outputs/catalog.json --report outputs/s0.md
```

筛选时可重复指定 `--exclude-dir` 排除相对目录；`--shop-report outputs/shops.md` 默认评测 11 个固定 S1 样本，配合 `--all-s1` 可评测清单内所有含商店的 S1 作品；`--lightq` 可附带运行 LightQ 回归。

## 相关文档

- [项目长期演进路线图](docs/ROADMAP.md)
- [《绯红编年史》模块设计说明](docs/scarlet/DESIGN.md)
- [《绯红编年史》全量关卡与图鉴数据库说明](datasets/scarlet/README.md)
- [《王女摇篮》历史路线核验报告](docs/scarlet/CRADLE_PLAN_VERIFICATION_REPORT.md)
- [玩家作品数据集与原生回放说明](datasets/README.md)
- [RGSS 数据与地图格式](docs/MAP_FORMAT.md) / [M1 模拟器设计](docs/SIMULATOR_DESIGN.md)
- [静态批量基准](docs/reports/S0_BENCHMARK_REPORT.md) / [商店基准](docs/reports/SHOP_BENCHMARK_REPORT.md) / [H5 筛选报告](docs/reports/H5_SCREEN_REPORT.md)
