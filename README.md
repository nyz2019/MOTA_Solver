# MOTA Solver

用 Python 分析固定数值魔塔、搜索通关路线，并逐步验算战斗、钥匙、楼梯和商店操作。项目包含两个入口层。原子模拟器研究单步动作及其规则，静态求解器把已支持的作品转成统一地图表示（IR），在给定时间内寻找路线，再用坐标级回放校验。

## 快速开始

需要 Python 3.10 或更新版本，使用标准库。从仓库根目录运行：

```bash
python3 -B -m unittest discover -s tests -v
python3 -B -m mota.datasets list
python3 -B -m mota.datasets build
```

数据构建首次使用网络下载固定版本的源文件并校验 SHA-256。默认输出为 `datasets/local/trajectories.jsonl`。缓存齐备后，可运行 `python3 -B -m mota.datasets build --offline`。单独验算一部作品可加 `--source mosaico` 或 `--source gaodebuchou`。

## 目录

```text
mota/
  adapters/        已审计的 LightQ 和 RMXP 7630 转换器
  datasets/        玩家作品导入与训练数据构建
  ir.py            静态地图、事件、商店及回放验算
  static_solver.py 静态路线搜索
  simulator.py     原子动作模拟
  exact.py         原子搜索与事件搜索的对照实现
tests/             单元测试与可选素材的集成测试
datasets/          模型训练数据的来源清单与说明
benchmarks/
  replays/         历史 LightQ 回放
docs/
  lightq/          LightQ 与区域求解研究
  reports/         历史实验和基准报告
```

## 玩家作品数据集

初始版本覆盖两部玩家自制作品。五条 Mosaico 开局路线用于训练，三层《MagicTowerGame》的完整通关路线作为独立评测。每条记录带作品版本、起始状态、目标和可验算的行动序列。五条 Mosaico 路线共享开局，属于同一部作品。这个规模适合验证数据管线或做求解器回归。

运行 `python3 -B -m mota.datasets fetch-candidates` 可下载经典 24 层、经典 50 层、新新魔塔、H5 作品和《星穹塔》等候选样例，复现细节见[数据集说明](datasets/README.md)。

## 分析自己的 RMXP 数据

筛选和基准支持显式指定一个解包后的 RMXP 游戏目录，或装有多个游戏的目录树。两个命令都可以独立运行。

```bash
mkdir -p outputs
python3 -B -m mota.corpus_screen --root /path/to/towers --json outputs/catalog.json
python3 -B -m mota.batch_bench --root /path/to/towers --catalog outputs/catalog.json --report outputs/s0.md
```

`--lightq` 可为批量基准额外运行 LightQ 回归。没有对应原始游戏数据时，依赖这些数据的历史集成测试会明确跳过。求解器的输入覆盖静态或已审计的规则。随机战斗、任意游戏脚本和很多动态机关需要逐作适配。限时搜索给出的路线可复验，最优性需要另外证明。

- 地图结构和事件解析见 [RGSS 数据与地图格式](docs/MAP_FORMAT.md)。
- 原子动作模型见 [M1 模拟器设计](docs/SIMULATOR_DESIGN.md)。
- 已有 7630 与 LightQ 结果见 [静态批量基准](docs/reports/S0_BENCHMARK_REPORT.md)和[商店基准](docs/reports/SHOP_BENCHMARK_REPORT.md)。
