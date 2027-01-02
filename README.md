# MOTA Solver

面向固定数值魔塔（经典 RMXP / H5mota / LightQ）与现代大型魔塔（《绯红编年史 ~ Chronicle of Scarlet ~》）的统一分析、求解与实时战术辅助平台。

项目采用**双主线解耦架构**：
- **通用魔塔求解体系（`mota/` + `rust/mota_rs/`）**：将多种经典引擎作品统一转换为标准中间表示（IR / Dynamic IR v2），通过 Python 与 Rust（PyO3 + Rayon）双后端进行路线搜索，并以坐标级 Replay Oracle 逐帧验算。
- **《绯红编年史》实时战术辅助与多模式求解体系（`scarlet/` + `rust/scarlet_rs/` + `datasets/scarlet/`）**：针对 44 战役 / 766 房间、含天赋/装备/地图技能/血点/血池/多阶段 Boss 的现代魔塔，结合全量静态数据库与只读实时存档感知，提供**挑战模式（C1–C6）Python/Rust 双后端深度求解、剧情模式（主/支线）出装与能力点联合规划、钥匙与能力门剪枝规划、以及可选 Python/Rust 后端的实时 Top-K 战术与多步路线顾问**。

## 快速开始

需要 Python 3.10+（核心测试仅依赖标准库与 `pytest`；可选 Rust 工具链用于编译 `mota_rs` / `scarlet_rs` 加速扩展）。从仓库根目录运行：

```bash
# 运行全仓单元测试
python -m pytest -q

# 通用魔塔数据集与离线基准
python -B -m mota.datasets list
python -B -m mota.datasets build --offline
python -B -m mota.datasets benchmark --offline

# 启动《绯红编年史》零注入实时多路线顾问（Qt6 桌面端 / 侧边栏 / 本地 HTTP Sidecar；口令仅运行时注入）
# Windows PowerShell 一键启动：.\scripts\launch_scarlet_overlay.ps1
python ScarletAdvisor.pyw
python -B -m scarlet.desktop_overlay --side right --port 8766
python -B -m scarlet.companion --serve --port 8766

# 《绯红编年史》挑战模式 C1–C6 深度求解与 Python vs Rust 对比基准
python -m scarlet.challenge_solver --maps all --backend compare --python-beam 24 --rust-beam 128 --max-steps 1200 --time-budget 2.0
python -m scarlet.challenge_solver --maps all --backend compare --python-beam 48 --rust-beam 256 --max-steps 1200 --time-budget 10.0

# 强制禁用 Rust 扩展验证纯 Python 优雅回退
SCARLET_DISABLE_RUST=1 python -m pytest -q tests/test_scarlet_integration.py tests/test_scarlet_challenge_solver.py tests/test_scarlet_rust_macro.py

# 运行 scarlet_rs Rust 单元测试与编译本地扩展
cargo test --manifest-path rust/scarlet_rs/Cargo.toml --no-default-features
cargo build --manifest-path rust/scarlet_rs/Cargo.toml --release --features extension-module --offline
cp rust/scarlet_rs/target/release/lib_rust_core.so scarlet/_rust_core.so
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
scarlet/                《绯红编年史》独立规则、求解与实时伴随辅助模块（与 mota/ 严格零交叉导入）
  live_save.py          纯 Python 只读 Godot 4 存档解析与残局对齐（含 equip_pool/formula/talent_point/hp_pool）
  universal_rules.py    全挑战 C1–C6 & 主/支线通用战斗、10 能力之种上限、玲珑魂水 BP 门、血精石血池与友军过滤引擎
  key_planner.py        5 类前沿门语义分类、能力门（咸门）No-Late-Skim 剪枝与全 44 战役钥匙兑换策略注册表
  story_planner.py      剧情模式战前出装（6 互斥类别/合成/重铸/折价卖出）、食物增益与天赋/能力之种联合规划器
  challenge_solver.py   挑战模式 C1–C6 深度 Python/Rust 并行求解器、10 项权威回放验算与对比评测 CLI
  advisor.py            状态感知单步战术顾问、临界点雷达、What-If 分析与剧情模式实时 story_plan 挂载
  route_advisor.py      实时残局 Top-K 多步可行路线规划器（4 策略 + 可选 Python/Rust 后端 + 纯 Python 独立回放校验）
  qt_app.py             Qt6 原生桌面实时战术顾问应用（入口：ScarletAdvisor.pyw）
  desktop_overlay.py    零依赖置顶桌面侧边栏（自动识别存档目录 + Windows 游戏窗口吸附）
  cradle_rules.py       《王女摇篮》(C1_Relic) v4 源码级验证规则（全 19 种特性 + Q 血嗜斩 + 血点）
  cradle_full_solver.py 《王女摇篮》原有全图求解器（完整保留，非覆盖）
  scarlet_rules.py      通用灾厄模式战斗、ATB 速度与血池规则
  rules.py / domain.py  可插拔 RuleSet 接口、三层属性（StatTriple）与固定配装领域模型
  context.py            四轴上下文门控（剧情/对话/菜单/转场/过期帧自动拦截）
  companion.py          本地 HTTP/JSON 实时辅助 Sidecar（/api/scarlet/live_advice, /routes, /story_plan, /settings）
  userdata.py           明文 Godot ConfigFile 与存档快照索引读取
  fast_hud.py / vision.py 零 OCR 模板 HUD 解码、网格贴图扫描与 RoomGraphBuilder
  rust_bridge.py        隔离的 rust/scarlet_rs PyO3 加速桥接（含 C1 v4 兼容接口 + 通用战斗/宏求解 + SCARLET_DISABLE_RUST 回退）
  overlay.html          本地交互式辅助面板（含 Top-K 多步路线对比卡片）
ScarletAdvisor.pyw      《绯红编年史》Qt6 桌面应用启动入口
scripts/
  launch_scarlet_overlay.ps1 Windows 一键启动脚本（无密钥落盘、安全输入口令）
  build_scarlet_exe.py       Windows 独立可执行文件打包脚本
rust/
  mota_rs/              通用魔塔 PyO3/Rust 核心引擎（Phase R1–R3：自适应 bitset、束搜索、确定性 Rayon 并行）
  scarlet_rs/           《绯红编年史》专用隔离 PyO3/Rust 引擎（保留 C1 v4 parity + 新增 universal_combat.rs & macro_search.rs）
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
  scarlet/              《绯红编年史》模块设计、Python vs Rust 基准报告与路线核验报告
  lightq/ / reports/    LightQ 研究文档与历次筛选/基准报告
tests/                  全仓单元测试、Rust/Python 一致性差分测试与集成测试
```

## 项目现状与已完成里程碑

### 1. 通用魔塔求解器与 Rust 核心（`mota/` + `rust/mota_rs/`）
- [x] **统一数据与基准体系**：覆盖 Mosaico、MagicTowerGame、Magic Tower Remake 2、星穹塔等原生对照与回放验算，支持 `ingest-local` 本地采集与 SHA-256 离线复现；实现 PCG 美学约束生成器（`pcg.py`）、制塔者审计工具（`audit.py`）、MOTA-Bench（`bench.py`）与可视化复盘器（`route_visualizer.html`）。
- [x] **Rust 核心引擎（Phase R1–R3）**：完成 `rust/mota_rs` 自适应位集、战斗/可达性/自由收集、完整 Rust 束搜索与启发式、以及确定性 Rayon 多线程并行与前缀救援；LightQ 提速 **42–46×**，RMXP 7630 S1 商店基准提升至 **36/47**。
- [x] **H5mota V2.10 / 24 层魔塔突破**：完成通用 V2.10 / 24F 适配（门控传送中继、敌人变异、特殊门、吸血与固定伤害特性），并在 Python/Rust 双端对齐 `max_ad` 攻防最大化模式、零买血优先剪枝（含伪装升级买血）、吸血叶子血瓶延迟与终端单向结算（24F 21F 达成 6796 HP / 6532 AD，24F 达成 6352 AD）。
- [x] **动态机制与原型能力**：完成 Dynamic IR v2 基座（`dynamic_ir.py`）、可选 C99 战损热路径（`fast_kernel.py`）、纯标准库学习型启发式（`neural_heuristic.py`）以及 H5mota 实时局部辅助 MVP（`assistant.py` + `h5mota_bridge.js`）。

### 2. 《绯红编年史》全模式规则、规划、求解与 Rust 加速体系（`scarlet/` + `rust/scarlet_rs/` + `datasets/scarlet/`）

已完成 **M1–M5** 全部核心里程碑与桌面/伴随基础设施：

- [x] **全量静态关卡与图鉴数据库**：完成全游戏 **44 个战役 / 766 个房间（0 解析错误）** 的结构化提取（6 挑战关 + 21 主线 + 16 支线 + 7 主城/枢纽），以及 8 类全量图鉴（842 敌人、365 技能、185 装备、88 天赋、138 道具、174+19 配方、18 商店、25 等级成长表），详阅 [`datasets/scarlet/README.md`](datasets/scarlet/README.md)。
- [x] **只读实时存档感知与桌面/伴随界面**：实现 `live_save.py` 纯 Python 只读 Godot 4 存档解析（支持 `equip_pool`、`formula`、`talent_point`、`max_talent_point`、`hp_pool`、`gameVariables` 及步骤 0 初始检测）、`qt_app.py` / `ScarletAdvisor.pyw` 原生 Qt6 桌面顾问、`desktop_overlay.py` 吸附侧边栏、`companion.py` 本地 HTTP Sidecar（含 `/api/scarlet/live_advice`、`/api/scarlet/routes`、`/api/scarlet/story_plan`、`/api/scarlet/settings`）与 `overlay.html`。
- [x] **M1 — 核验游戏核心机制与通用战斗规则（`scarlet/universal_rules.py`）**：
  - **战役结束后统一升级结算（零局内升级）**：局内不存在“刷级增益”，仅能力点、属性宝石与能力之种产生即时战斗收益；已全面移除所有残余局内经验/升级评分偏置并对齐 `codex/levels.json` 索引与 Lv.25 上限。
  - **全 10 种能力之种（ID `74..83`）与等级属性上限**：完整支持基础 5 种与 `·极` 5 种能力之种，严格按 `codex/levels.json` `*_max` 上限截断。
  - **`玲珑魂水` Lv0–8 血点开门与回血合法性**：Lv0–4（含全部 C1–C6 挑战模式）**禁止血点开门**；Lv5–6 仅允许 1 BP 开黄门；Lv7–8 允许 1 BP 开黄门、3 BP 开蓝门；红门/绿门永不可血点强开；回血与回蓝按 `20%/25%/30%` + `0/2/3 MP` 精确缩放。
  - **`血精石`（`hp_pool`）溢出储存与过量生命保留**：支持溢出治疗 1:1 存入血池、`R` 键无血点提取、可配置填充阈值（C2【复仇】分支默认 `0.49` 以保持 `<50% HP` 触发）、以及拾取 `HPMAX` / 战后净回血时保留过量生命（overheal）。
  - **通用战斗、独特装备与友军过滤**：解析 30/30 `equipArr` 词条、6 大互斥独特装备类别（`鞋类`/`魔盾类`/`挂坠类`/`魔药类`/`钥匙盒类`/`传奇级别`）、6 分支状态钩子、15+ 高频 C2–C6 敌方技能与 `is_allied_unit` 友军单位过滤（过滤 C6 等地图 243 名友军单位），同时完整保留 `cradle_rules.py` v4 与 `cradle_full_solver.py` 源码级 parity。
- [x] **M2 — 钥匙使用与能力门（咸门）规划器（`scarlet/key_planner.py`）**：
  - 实现前沿门 5 语义分类（`mandatory_progression`、`ability_door`、`key_exchange_pocket`、`resource_door`、`symmetric_entry`），处理全库错名门与多钥匙门。
  - **开局未咸、后期必亏（No-Late-Skim Dominance）剪枝**：`AbilityDoorDominanceTracker` 永久剪除开局/入区即可开启但在战前被跳过的纯属性能力门。
  - **全 44 战役 / 50 关卡 JSON 审计后的钥匙颜色兑换策略注册表**：仅 `C4_Clocktower`/`M21_Clocktower`（`Clocktower-08 (16, 10)`）与 `C6_Juggernaut`/`M34_Juggernaut`（`Juggernaut-03 (8, 2)`）允许可重复黄↔蓝 NPC 互换（`allows_arbitrary_exchange=True`）；`M15_WitchForest` 仅支持多余钥匙换铜币；其余 41 张剧情/支线/主城地图及 `C1`/`C2`/`C3`/`C5` 严格按色锁定（`allows_arbitrary_exchange=False`）。
- [x] **M3 — 剧情模式战前出装与能力点联合优化器（`scarlet/story_planner.py`）**：
  - **出装规划**：1 武器 + 至多 4 饰品，严格满足 6 大互斥独特装备类别并过滤测试/作废装备，区分 `upgrade_craft`（`formulaType=2`，100% 无损继承）、`recast_reforge`（`formulaType=3`，0 金币分支重铸）与 `sell_with_loss`（卖装备非全额返还，默认 `sell_refund_ratio=0.50` 可配置，明确计算 `gold_lost` 并提示），同时联动战前食物增益与 `【血族】` 激活条件。
  - **能力点与种子联合规划**：遵循 `codex/talents.json` 前置阈值、分支冲突、六觉醒互斥与 `凡庸之恶` 觉醒精通优先规则，并与 `levels.json` 上限截断的能力之种（`74..83`）进行联合金币预算分配。
  - **实时集成**：提供 `GET/POST /api/scarlet/story_plan` 独立接口，并集成至 `advisor.py` / `/api/scarlet/live_advice`（剧情模式存档自动附带 `story_plan`，挑战模式自动跳过、零额外开销，支持 `include_story_plan=True|False|None`）。
- [x] **M4 & M5 — 挑战模式深度求解器、非覆盖 Rust 通用宏求解器与可选后端集成（`scarlet/challenge_solver.py` + `rust/scarlet_rs` + `scarlet/route_advisor.py`）**：
  - **非覆盖并存**：完整保留原有 `cradle_full_solver.py`、`route_advisor.py`、`solver.py` 与 `rust/scarlet_rs` C1 v4 导出，新增通用战斗（`universal_combat.rs`）与突破 128 事件上限的多字位集 Rayon 并行宏求解器（`macro_search.rs`，支持最高 2,560 事件 / 1,280 阻挡物 / 256 纯能力门）。
  - **实时路线规划可选后端**：`plan_live_routes(..., backend="auto"|"python"|"rust")` 与 `GET/POST /api/scarlet/routes?backend=auto|python|rust` 支持一键选择批量 Rust 战斗加速或纯 Python 引擎，每条输出路线均由纯 Python `verify_route_replay` 独立复核；设置 `SCARLET_DISABLE_RUST=1` 时自动优雅回退纯 Python（显式请求 `backend="rust"` 返回明确 `RuntimeError` / HTTP 400）。
  - **Python vs Rust 实测基准摘要**（完整数据、分析与复现命令见 [`docs/scarlet/PYTHON_VS_RUST_BENCHMARK.md`](docs/scarlet/PYTHON_VS_RUST_BENCHMARK.md)）：
    - **双端一致性**：**771/771** 唯一 C1–C6 怪物战斗评估 **0 偏差**；**24/24** 组运行 100% 通过 10 项权威 Python 回放校验（0 战损误差、0 非法血点门、0 局内升级、0 友军误击）。
    - **吞吐加速**：在 M6 阶段纯 Python 热循环优化（提速 2.5×–15×）后，10 秒预算下 Rust 较纯 Python 仍保持 **2.97×–24.30×** 吞吐优势（`C6_Juggernaut` `2.97×` 至 `C1_Relic` `24.30×`；2 秒预算下 **4.41×–19.73×**）。
    - **解质量突破（诚实标注 `PARTIAL`）**：在 `C1_Relic` 上，通用宏求解器推进至 **`76/214` 经验怪**（2s Rust `bw=128`，`2,009.3 ms`，`287 HP`）与 **`73/214` 经验怪**（10s Python 与 Rust `bw=256`，`4,079.7 ms`，`503 HP`），大幅突破原有 `cradle_full_solver.py` 的 `57/214` 停滞（`INCOMPLETE`, `366/3,000` HP）；在 `C3` 提升至 `54/500` + `5,342 HP`（Python `51/500` + `1,925 HP`，已含 `共亡协志`/`炼金矩阵` 精确血量加成）、`C5` 血池增至 `+85,667`（Python `+81,236`）、`C6` 推进至 `27/583` 经验怪 + `3/12` 种子 + `17` 钥匙（2s 预算下 Rust `18/583` vs Python `2/583`）。目前 C1–C6 仍处于 `PARTIAL` 阶段（尚待补齐主动地图技能与分层宏子目标规划以冲击 100% `CLEARED`）。

| 挑战关（10.0s 预算） | Python 状态 / 进度 | Rust 状态 / 进度 | Rust 剩血 (+血池) / 剩钥匙 | Rust 加速比 | 回放验算 |
|---|---|---|---|---:|:---:|
| `C1_Relic` | `PARTIAL` · 73/214 怪 · 503 HP | `PARTIAL` · **73/214 怪**（2s 达 **76/214**） | 503 (+0) / 0 | **24.30×** | PASS |
| `C2_Temple` | `PARTIAL` · 40/324 怪 · 1 钥 | `PARTIAL` · **41/324 怪** · 1 钥 | 910 (+0) / 1 | **6.52×** | PASS |
| `C3_AlchemistTower` | `PARTIAL` · 51/500 怪 · 1,925 HP | `PARTIAL` · **54/500 怪** · **5,342 HP** | **5,342** (+0) / 1 | **7.32×** | PASS |
| `C4_Clocktower` | `PARTIAL` · 2/408 怪 · 135.7 ms | `PARTIAL` · 2/408 怪 · **67.5 ms** | 3,761 (+0) / 5 | **4.81×** | PASS |
| `C5_Trials5` | `PARTIAL` · 15/195 怪 · +81,236 池 | `PARTIAL` · 15/195 怪 · **+85,667 池** | 27,500 (**+85,667**) / 2 | **4.63×** | PASS |
| `C6_Juggernaut` | `PARTIAL` · 27/583 怪 · 3/12 种子 | `PARTIAL` · **27/583 怪** · **3/12 种子** | 9,387 (+0) / 17 | **2.97×** | PASS |

### Companion HTTP API 速览（`scarlet/companion.py`）

- `GET /api/scarlet/live_advice`（别名 `/api/scarlet/advise`）与 `POST /api/scarlet/live_advice`：返回实时战术建议、临界点雷达、What-If、Top-K 多步路线（`route_plans`）及剧情模式 `story_plan`；支持 `backend=auto|python|rust`、`include_story_plan=true|false`、`story_target_map_id`、`sell_refund_ratio` 查询或 JSON 参数。
- `GET /api/scarlet/routes` 与 `POST /api/scarlet/routes`：返回实时残局多步路线规划结果，支持 `backend=auto|python|rust`、`top_routes`、`route_horizon`/`horizon`、`beam_width`、`time_budget_ms`、`blood_pool_fill_ratio`；非法 `backend` 或禁用 Rust 时显式请求 `backend=rust` 返回 HTTP 400 JSON 错误。
- `GET /api/scarlet/story_plan` 与 `POST /api/scarlet/story_plan`：剧情模式战前出装、合成/重铸/卖装折损、食物增益、天赋树与能力之种联合规划接口（支持 `target_map_id`、`sell_refund_ratio`、`budget_gold`）。
- `GET/POST /api/scarlet/settings`、`/health`、`/api/scarlet/context`：只读存档目录与口令配置及上下文门控状态查询。

---

## 下一阶段规划（Next-Stage Milestones）

### 主线 A（核心重心）：《绯红编年史》下一阶段里程碑

在已完成 **M1–M5**（核心机制修正、钥匙与能力门规划、剧情模式出装与能力点优化、挑战模式 Rust 通用宏求解器与实时顾问集成）的基础上，下一阶段聚焦攻克 `docs/scarlet/PYTHON_VS_RUST_BENCHMARK.md §5` 定位的真实结构性瓶颈：

- [ ] **Next-1（M6 全量 E2E 验收与 Tier-5 对抗式加固）**：完成全量 4 层不透明盒端到端测试验收与白盒 Tier-5 边界对抗测试加固，确保无回归、零交叉依赖、仓库零敏感文件。
- [ ] **Next-2（主动地图技能 `10005`–`30009` 完整建模）**：将除 `10002`（Q 血嗜斩）外的法师与各分支主动地图技能（如 C4 `10034 以太飞弹`、`10037 暗之艺术`、`30001 星火崩坠` 及 C2/C3/C5/C6 专属主动技）接入 Python 与 Rust 求解引擎，突破 `C4_Clocktower` 纯平 A 瓶颈。
- [ ] **Next-3（动态拓扑屏障、陷阱扣血权衡与局内换装）**：将 `RegionBarrierEvent.gd`（如 `Clocktower-10/22` 旋转齿轮桥、条件开关门）、可选高伤 `TrapEvent.gd`（熔岩/尖刺扣血通行与收益权衡）以及剧情模式 `equip_pool` 局内动态换装纳入宏搜索状态空间。
- [ ] **Next-4（分层宏子目标规划器 — 冲击 C1–C6 100% `CLEARED`）**：在当前 `C1_Relic` `73–76/214` 进展基础上，引入分层宏里程碑/子目标搜索（例如 C1 蓝池预留 + `秘法祭司` 协同 Q 削血循环 + 三阶段 `苏尔特之影` 击破路径），推进 C1–C6 完整通关并持续刷新更高剩血与剩钥匙记录。
- [ ] **Next-5（桌面端 Qt6 / Web Overlay UI 深度整合与跨平台 CI）**：在 `scarlet/qt_app.py` 与 `scarlet/overlay.html` 中直接可视化 `story_plan` 出装/天赋/能力之种卡片、钥匙兑换与咸门剪枝提示、以及 Rust/Python 后端切换控件，并补齐跨平台预编译与性能回归监控。

---

### 主线 B：通用魔塔引擎（H5mota / RMXP / 星穹塔 / Rust 核心）演进

- [ ] **H5mota 长尾与原生验证**：基于 `feat/h5-mota-24f` 成果，继续攻克经典 50 层与复杂脚本/远程商店塔，并接入 Node.js 原生引擎做跨引擎逐步回放对照。
- [ ] **RMXP S1 长尾攻克**：在当前 S1 36/47 的基础上，结合 [24 座未解魔塔审计](docs/reports/UNSOLVED_TOWERS_AUDIT.md)，攻克剩余 11 座高难塔（带变量副作用的暗墙、复杂钥匙/商店长程耦合与非标胜利谓词）。
- [ ] **Dynamic IR v2 对接《星穹塔》**：将 `dynamic_ir.py` 对接到《星穹塔》完整楼层适配器，逐项验证暗墙、灼域、罗盘与镜面跃迁的原生一致性。
- [ ] **学习引导搜索与跨平台 Rust CI**：将 `neural_heuristic.py` 扩展为基于压缩区域-事件图的价值/策略模型；补齐 `mota_rs` 与 `scarlet_rs` 的自动化构建、parity 差分测试与性能回归监控。

---

### 主线 C：工程规范与仓库边界

- **严格零商业资产、零密钥与零临时元数据入库**：商业游戏本体（`.exe`/`.dll`/`.pck`）、解包原始二进制资源、玩家存档（`.save`）、本地加密口令与代理协作目录（`.agents/`）严禁提交至仓库；仓库内仅保留开源代码、结构化脱敏数据表与合成测试。
- **双主线隔离与测试守门**：保持 `mota/` 与 `scarlet/` 双向零交叉导入、只读零注入交互；合入 `main` 前须通过 `python -m pytest -q`、Rust 单元测试（`cargo test`）以及 `SCARLET_DISABLE_RUST=1` 纯 Python 回退验证。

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
- [《绯红编年史》Python vs Rust 求解器基准与一致性报告](docs/scarlet/PYTHON_VS_RUST_BENCHMARK.md)
- [《绯红编年史》全量关卡与图鉴数据库说明](datasets/scarlet/README.md)
- [《王女摇篮》历史路线核验报告](docs/scarlet/CRADLE_PLAN_VERIFICATION_REPORT.md)
- [玩家作品数据集与原生回放说明](datasets/README.md)
- [RGSS 数据与地图格式](docs/MAP_FORMAT.md) / [M1 模拟器设计](docs/SIMULATOR_DESIGN.md)
- [静态批量基准](docs/reports/S0_BENCHMARK_REPORT.md) / [商店基准](docs/reports/SHOP_BENCHMARK_REPORT.md) / [H5 筛选报告](docs/reports/H5_SCREEN_REPORT.md)
