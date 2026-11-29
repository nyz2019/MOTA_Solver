# MOTA Solver

用 Python 分析固定数值魔塔、搜索通关路线，并逐步验算战斗、钥匙、楼梯和商店操作。项目包含两个入口层。原子模拟器研究单步动作及其规则，静态求解器把已支持的作品转成统一地图表示（IR），在给定时间内寻找路线，再用坐标级回放校验。

## 快速开始

需要 Python 3.10 或更新版本，使用标准库。从仓库根目录运行：

```bash
python3 -B -m unittest discover -s tests -v
python3 -B -m mota.datasets list
python3 -B -m mota.datasets build
python3 -B -m mota.datasets benchmark --offline
```

数据构建首次使用网络下载固定版本的源文件并校验 SHA-256。默认输出为 `datasets/local/trajectories.jsonl`。缓存齐备后，可运行 `python3 -B -m mota.datasets build --offline`。单独验算一部作品可加 `--source mosaico` 或 `--source gaodebuchou`。

## 目录

```text
mota/
  adapters/        已审计的 LightQ、RMXP 7630 与 H5mota (mota-js) 转换器
  datasets/        玩家作品导入、训练数据构建与基准评测
  ir.py            静态地图、事件、商店及回放验算（Replay Oracle）
  dynamic_ir.py    动态机制 IR v2（开关 / 主动道具 / 灼域 / 罗盘 / 血池 / 技能冷却）与搜索
  static_solver.py 静态路线搜索（束搜索 / LNS / 健康检查与诊断）
  fast_kernel.py   可选 C99 战损热路径加速内核（`_fast_kernel.c`，自动回退纯 Python）
  neural_heuristic.py 纯 Python 学习型价值启发式（基于验算轨迹拟合，接入束搜索）
  assistant.py     实时游玩辅助核心（局部规划 / 临界点雷达 / 商店 What-If / HTTP Sidecar）
  audit.py         制塔者审计工具（死锁 / 钥匙平衡 / 逃课路线检测）
  bench.py         MOTA-Bench 标准化跨套件评测入口（PCG / Dynamic IR v2）
  corpus_screen.py RMXP 语料三阶段筛选管线
  h5_screen.py     H5mota 作品静态筛选与阻塞归因
  batch_bench.py   S0 与商店专项批量基准入口
  simulator.py     原子动作模拟
  exact.py         原子搜索与事件搜索的对照实现
tools/
  h5mota_bridge.js H5mota 网页实时辅助悬浮窗桥接脚本（MVP）
  route_visualizer.html 零依赖交互式路线复盘可视化器
tests/             单元测试与可选素材的集成测试
datasets/          模型训练数据的来源清单与说明
benchmarks/
  replays/         历史 LightQ 回放与原生检查点
  native/          原生引擎回放驱动
docs/
  ROADMAP.md       长期演进架构与专题设计（外置辅助 / 生成塔 / 语料 / 求解器）
  lightq/          LightQ 与区域求解研究
  reports/         历史实验、筛选与基准报告
```

## 玩家作品数据集

统一数据集覆盖三部玩家作品。五条 Mosaico 开局路线用于训练。评测包含《MagicTowerGame》的完整通关，以及《Magic Tower Remake 2》普通难度首次到达 3F 的检查点。每条轨迹带作品版本、起始状态、目标和可验算的行动序列。五条 Mosaico 路线共享开局，属于同一部作品。

运行 `python3 -B -m mota.datasets fetch-candidates` 可下载经典 24 层、经典 50 层、新新魔塔、H5 作品和《星穹塔》等候选样例，复现细节见[数据集说明](datasets/README.md)。

## 开发计划与 TODO

用同一个基准入口运行不同用例集合。作品适配器负责将原作地图和规则转换为 IR，求解器搜索路线，Replay Oracle 逐步验算。按作品划分训练和评测，完整通关和开局检查点分别报告。完整的长期架构与设计细节见[项目演进路线图](docs/ROADMAP.md)。

### 已完成里程碑

- [x] **基础基准**以三层《MagicTowerGame》做完整通关评测，用 `--suite regression` 运行 Mosaico 的五条开局回归。报告搜索预算、回放结果、终局 HP、最低 HP 和耗时。[运行方式与报告字段](datasets/README.md#基准评测)
- [x] **直链下载**支持为候选文件指定 HTTPS 直链和 SHA-256，文件可缓存到 `datasets/local/` 并离线校验。
- [x] **回放契约**导出并验算商店费用、货币和逐步金币，用合成用例覆盖错误账目和旧回放兼容。
- [x] **S1 商店基准**恢复 11 个历史固定样本，报告缺少的样本，并提供 `--all-s1` 选项。
- [x] **旧语料路径与筛选**两套命令共用 `resolve_corpus_root()`，`--root` 优先于显式设置的 `MOTA_LEGACY_CORPUS`。筛选时可用 `--exclude-dir` 排除相对目录。
- [x] **跨语料评测**在报告中标明搜索预算，明确状态对应关系，并使用同一组未通关诊断字段。[评测口径](datasets/README.md#基准评测)
- [x] **新作品检查点**固定砖需《Magic Tower Remake 2》的作者发布版本并核对 MIT 授权，加入经回放验算的 1F 到 3F 开局评测。
- [x] **Mosaico 原生对照与进阶检查点**用上游 C 引擎验算五条开局路线，以及绕开 6F 商店到达 7F 和 8F 的两条路线。[原生回放命令](datasets/README.md#mosaico-原生回放)
- [x] **Mosaico 源码数值**从固定版本的 `tower.c` 读取开局属性、怪物数值与金币、楼层倍率和道具效果。
- [x] **《星穹塔》原生基准**在固定版本上回放原生通关路线，另用独立 Python 规则核对灼域、倍血道具、罗盘和镜面跃迁。[《星穹塔》原生回放](datasets/README.md#星穹塔原生回放)
- [x] **《星穹塔》开局求解**统一求解器搜索首达 3F 和 5F 的两条研究路线，逐步对照原版引擎，覆盖 4F 祭坛计次定价。[开局求解和原生对照](datasets/README.md#星穹塔开局求解)
- [x] **合作分支合入**已完成 `master` 与 `codex/player-tower-benchmark` 向 `main` 的统一合并（含收费门、EXP/LP 商店、远程加点、7630 命名特性、健康检查、H5mota 适配原型与搜索诊断），并清理冗余分支。

### 下一阶段 TODO

#### Phase 1：公开经典塔与多引擎语料扩充
- [x] **本地优先采集与固定工具**已实现 `python3 -B -m mota.datasets ingest-local`（[ingest.py](mota/datasets/ingest.py)），支持本地下载 H5mota / 百度贴吧 / RMXP 作品后自动计算 SHA-256、登记授权与来源并离线验算。
- [ ] **H5mota（`mota-js`）适配深化**已完成 V2.8.1/V2.9 常见插件与函数哈希白名单（`itemShop`/`shop`/`init` 变体）、`special 7/8/9`（破甲/反击/净化）静态建模与真实作品首杀（`h5mota_Hedgehogqinmin1`）；剩余长尾为经典 24/50 层、复杂远程商店/脚本事件及 Node.js 原生回放对照。
- [ ] **贴吧与 RMXP 长尾攻克**基于[24 座未解魔塔审计](docs/reports/UNSOLVED_TOWERS_AUDIT.md)，继续解决 S0/S1 搜索瓶颈、带变量副作用的暗墙及特殊胜利谓词。

#### Phase 2：符合设计美学与逻辑的程序化生成塔（PCG）
- [x] **美学约束生成器与 Solver-in-the-Loop 质量筛选**已实现 [pcg.py](mota/datasets/pcg.py)（对称房间骨架、跨层锁-钥 DAG、`breakpoint`/`red_sea`/`shop_tactical` 三套主题、贪心基线反例差距与美学评分门控）。
- [x] **合成数据集独立划分**已接入 `python3 -B -m mota.datasets generate-synthetic`，以 `split: "synthetic"` 导出经 Replay Oracle 验算的合成轨迹，与人类作品 `test` 集严格隔离。

#### Phase 3：动态机制 IR v2 与高性能求解
- [x] **动态机制 IR v2 基座**已实现 [dynamic_ir.py](mota/dynamic_ir.py)，支持开关位、机关门、主动道具（倍血/镜面跃迁）、灼域伤害、血池回复与主动技能冷却及独立回放验算。
- [ ] **《星穹塔》全动态机制对接**将 [dynamic_ir.py](mota/dynamic_ir.py) 对接到《星穹塔》真实楼层适配器，逐项对照原版 Node.js 引擎。
- [x] **高性能求解内核（可选 C99 扩展）**已实现零第三方依赖的 [fast_kernel.py](mota/fast_kernel.py) + [_fast_kernel.c](mota/_fast_kernel.c)（`python3 -B -m mota.fast_kernel --build --bench`），覆盖 7/8/9/10 元组与 `special 7/8/9` 战损热路径（批量加速约 16x），未编译时自动无感回退纯 Python。
- [x] **学习引导搜索原型（Learned Value Heuristic）**已实现纯标准库 [neural_heuristic.py](mota/neural_heuristic.py)，支持从 Replay Oracle JSONL 轨迹拟合价值权重并接入 `bucketed_beam_search(priority_fn=...)`；后续可演进为图神经网络（GNN）价值/策略模型。

#### Phase 4：外置实时游玩辅助程序（终极形态）
- [x] **实时局部求解引擎（Local-Horizon & What-If）**已实现 [assistant.py](mota/assistant.py)，支持 PCG / H5mota（`--h5`）/ RMXP（`--rmxp`）加载，任意中途状态限时规划下一步、临界点雷达、商店边际收益排序、死锁预警与本地 HTTP/JSON Sidecar（`--serve`）。
- [x] **H5mota 实时辅助 MVP**已提供浏览器端悬浮窗桥接脚本 [h5mota_bridge.js](tools/h5mota_bridge.js)，可直连本地 Companion 服务渲染实时推荐与临界点提示。
- [ ] **现代桌面魔塔适配（以《绯红编年史》为标杆）**结合本地安装目录的数据/存档解析（通过环境变量 `MOTA_SCARLET_DIR` 读取，不将商业游戏资源提交进仓库）与无侵入截屏/OCR 兜底，逐步建模天赋、装备、技能冷却与血池等现代魔塔机制。

#### Phase 5：生态工具与开放基准
- [x] **制塔者审计工具（Designer Audit / Lint）**已实现 [audit.py](mota/audit.py)，支持 PCG / H5mota / RMXP 塔的静态健康检查、钥匙供需失衡、低策略深度及潜在逃课路线检测。
- [x] **交互式路线复盘可视化器**已实现零依赖静态页面 [route_visualizer.html](tools/route_visualizer.html)，支持载入 Replay Oracle JSON/JSONL 播放步骤、查看 HP 曲线与楼层足迹。
- [x] **标准化开放基准（MOTA-Bench）**已实现 [bench.py](mota/bench.py)，统一 PCG 合成套件与 Dynamic IR v2 套件的 JSON/Markdown 评测报告与反贪心差距统计。

## 分析自己的 RMXP 数据

筛选和基准支持显式指定一个解包后的 RMXP 游戏目录，或装有多个游戏的目录树。两个命令都可以独立运行。可用 `--root` 指定目录，也可设置 `MOTA_LEGACY_CORPUS` 作为默认值。

```bash
mkdir -p outputs
python3 -B -m mota.corpus_screen --root /path/to/towers --json outputs/catalog.json
python3 -B -m mota.batch_bench --root /path/to/towers --catalog outputs/catalog.json --report outputs/s0.md
```

筛选时可以重复指定 `--exclude-dir`，例如 `--exclude-dir backup --exclude-dir exports/old`。批量基准可通过 `--catalog` 读取筛选后的清单。`--shop-report outputs/shops.md` 默认使用 11 个固定 S1 样本并列出缺少的项目，配合 `--all-s1` 可评测清单内所有有商店的 S1 作品。

历史 RMXP 集成测试通过 `MOTA_LEGACY_CORPUS` 显式启用。`--lightq` 可为批量基准额外运行 LightQ 回归。没有对应原始游戏数据时，依赖这些数据的历史集成测试会明确跳过。求解器的输入覆盖静态或已审计的规则。随机战斗、任意游戏脚本和很多动态机关需要逐作适配。限时搜索给出的路线可复验，最优性需要另外证明。

- 长期迭代架构与专题设计见 [项目演进路线图](docs/ROADMAP.md)。
- 地图结构和事件解析见 [RGSS 数据与地图格式](docs/MAP_FORMAT.md)。
- 原子动作模型见 [M1 模拟器设计](docs/SIMULATOR_DESIGN.md)。
- 已有 7630、H5 与 LightQ 结果见 [静态批量基准](docs/reports/S0_BENCHMARK_REPORT.md)、[商店基准](docs/reports/SHOP_BENCHMARK_REPORT.md)和[H5 筛选报告](docs/reports/H5_SCREEN_REPORT.md)。
