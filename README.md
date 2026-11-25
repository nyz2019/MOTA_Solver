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
  adapters/        已审计的 LightQ 和 RMXP 7630 转换器
  datasets/        玩家作品导入、训练数据构建与基准评测
  ir.py            静态地图、事件、商店及回放验算
  static_solver.py 静态路线搜索
  simulator.py     原子动作模拟
  exact.py         原子搜索与事件搜索的对照实现
tests/             单元测试与可选素材的集成测试
datasets/          模型训练数据的来源清单与说明
benchmarks/
  replays/         历史 LightQ 回放与原生检查点
  native/          原生引擎回放驱动
docs/
  lightq/          LightQ 与区域求解研究
  reports/         历史实验和基准报告
```

## 玩家作品数据集

统一数据集覆盖三部玩家作品。五条 Mosaico 开局路线用于训练。评测包含《MagicTowerGame》的完整通关，以及《Magic Tower Remake 2》普通难度首次到达 3F 的检查点。每条轨迹带作品版本、起始状态、目标和可验算的行动序列。五条 Mosaico 路线共享开局，属于同一部作品。

运行 `python3 -B -m mota.datasets fetch-candidates` 可下载经典 24 层、经典 50 层、新新魔塔、H5 作品和《星穹塔》等候选样例，复现细节见[数据集说明](datasets/README.md)。

## 开发计划与 TODO

用同一个基准入口运行不同用例集合。作品适配器负责将原作地图和规则转换为 IR，求解器搜索路线，Replay Oracle 逐步验算。按作品划分训练和评测，完整通关和开局检查点分别报告。

- [x] **基础基准**以三层《MagicTowerGame》做完整通关评测，用 `--suite regression` 运行 Mosaico 的五条开局回归。报告搜索预算、回放结果、终局 HP、最低 HP 和耗时。[运行方式与报告字段](datasets/README.md#基准评测)
- [x] **直链下载**支持为候选文件指定 HTTPS 直链和 SHA-256，文件可缓存到 `datasets/local/` 并离线校验。
- [x] **回放契约**导出并验算商店费用、货币和逐步金币，用合成用例覆盖错误账目和旧回放兼容。
- [x] **S1 商店基准**恢复 11 个历史固定样本，报告缺少的样本，并提供 `--all-s1` 选项。
- [x] **旧语料路径与筛选**统一显式的 `MOTA_LEGACY_CORPUS` 测试入口，在筛选时用 `--exclude-dir` 排除相对目录。
- [x] **跨语料评测**在报告中标明搜索预算，明确状态对应关系，并使用同一组未通关诊断字段。[评测口径](datasets/README.md#基准评测)
- [x] **新作品检查点**固定砖需《Magic Tower Remake 2》的作者发布版本并核对 MIT 授权，加入经回放验算的 1F 到 3F 开局评测。
- [x] **Mosaico 原生对照与进阶检查点**用上游 C 引擎验算五条开局路线，以及绕开 6F 商店到达 7F 和 8F 的两条路线。[原生回放命令](datasets/README.md#mosaico-原生回放)
- [x] **《星穹塔》原生基准**在固定版本上回放原生通关路线，另用独立 Python 规则核对灼域、倍血道具、罗盘和镜面跃迁。[《星穹塔》原生回放](datasets/README.md#星穹塔原生回放)
- [ ] **收费门对接**收到合作方的实现提交后，先用合成用例核对余额、费用、通行和回放，再决定是否纳入共同基准。
- [ ] **H5 与贴吧原站采样**取得可固定版本和授权的下载后，核对规则并验算路线。云环境请求原站仍返回 HTTP 403。[候选出处](datasets/README.md#经典版本与-h5-取样)
- [ ] **《星穹塔》统一状态与动作**继续把原生回放覆盖的机制接入可搜索状态，逐项核对地图变化、状态和动作，再加入统一求解基准。

## 分析自己的 RMXP 数据

筛选和基准支持显式指定一个解包后的 RMXP 游戏目录，或装有多个游戏的目录树。两个命令都可以独立运行。

```bash
mkdir -p outputs
python3 -B -m mota.corpus_screen --root /path/to/towers --json outputs/catalog.json
python3 -B -m mota.batch_bench --root /path/to/towers --catalog outputs/catalog.json --report outputs/s0.md
```

筛选时可以重复指定 `--exclude-dir`，例如 `--exclude-dir backup --exclude-dir exports/old`。批量基准可通过 `--catalog` 读取筛选后的清单。`--shop-report outputs/shops.md` 默认使用 11 个固定 S1 样本并列出缺少的项目，配合 `--all-s1` 可评测清单内所有有商店的 S1 作品。

历史 RMXP 集成测试通过 `MOTA_LEGACY_CORPUS` 显式启用。`--lightq` 可为批量基准额外运行 LightQ 回归。没有对应原始游戏数据时，依赖这些数据的历史集成测试会明确跳过。求解器的输入覆盖静态或已审计的规则。随机战斗、任意游戏脚本和很多动态机关需要逐作适配。限时搜索给出的路线可复验，最优性需要另外证明。

- 地图结构和事件解析见 [RGSS 数据与地图格式](docs/MAP_FORMAT.md)。
- 原子动作模型见 [M1 模拟器设计](docs/SIMULATOR_DESIGN.md)。
- 已有 7630 与 LightQ 结果见 [静态批量基准](docs/reports/S0_BENCHMARK_REPORT.md)和[商店基准](docs/reports/SHOP_BENCHMARK_REPORT.md)。
