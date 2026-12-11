# 玩家作品数据集

`sources.json` 固定每部作品的版本、文件哈希、导入适配器、授权信息和数据划分。本地下载与生成结果放在 `local/`。导入器只读取地图和规则数据，构建时无需启动原作。

| 作品 | 范围 | 划分 | 来源 |
| --- | --- | --- | --- |
| Mosaico Magic Tower | 从新档 1F 到达 2F、3F、4F、5F、6F 的五条路线 | train | [Ponkan 的 50 层原创作品，MIT](https://github.com/Wzdhehe/mosaico-magic-tower/tree/54ab5824eb3c7115999d508fa57c0b6dd903c1d0) |
| MagicTowerGame | 三层完整通关，包含战斗、钥匙、门和购买 | test | [GaoDeBuChou 的三层作品，Unlicense](https://github.com/GaoDeBuChou/MagicTowerGame/tree/2b1dc7b8e16e7cce4e99553d0bff0d6f995f3c0f) |
| Magic Tower Remake 2 | 普通难度新档首次到达 3F 的开局检查点 | test | [砖需的作品，MIT](https://github.com/xphost008/magic-tower/tree/3445fb58a5756a7416ca9f27734d258be53de2b1) |

划分按作品进行。Mosaico 的开局样本存在前缀重叠。更高楼层的动态任务、机关和传送需要单独审计。Magic Tower Remake 2 的开局适配保留原作的 `round()` 战斗结算、传话人互动和上下楼落点。2F 的机关门由本检查点内无法破防的高阶守卫控制，按封闭处理。

## 生成和使用

```bash
python3 -B -m mota.datasets list
python3 -B -m mota.datasets build --output datasets/local/trajectories.jsonl
python3 -B -m mota.datasets build --offline
```

`--source` 可以重复指定作品，`--seconds` 和 `--width` 控制每条路线的搜索预算。只有全部选中样本都找到完整路线且通过回放验算时，才会替换输出。限时搜索的具体路线可能随预算或机器性能变化。`research` 来源需显式选中，默认写到 `datasets/local/research-trajectories.jsonl`。

每行 JSON 包含以下字段。

- `work` 对应作品 ID、固定版本、来源和划分。来源可记为仓库 `repository` 或发布页 `source_url`。可用作品 ID 回查 `sources.json` 并从相同源文件恢复地图输入。
- `tower` 包含案例范围、起始状态、目标事件和终止位置。游戏直接弹出胜利状态时，终止位置可以是 IR 的哨兵坐标。
- `label` 包含通关及最低 HP、终局金币、事件统计和路线。路线保留 Replay Oracle 生成的字段。每步包含步行列表、接触方向、事件坐标和结算状态。商店记录包含 `选项索引`、`花费` 和 `货币`。作品持有金币状态时，每步记录 `金币`。
- `search` 记录搜索时间预算和束宽。

旧版 JSONL 可以照常回放。旧路线可省略新增的费用、货币和无商店作品的逐步金币，已有的账目字段仍会校验。新生成路线会在严格模式下检查这些字段的完整性和正确性。

## 基准评测

```bash
python3 -B -m mota.datasets benchmark --offline
python3 -B -m mota.datasets benchmark --offline --suite regression
python3 -B -m mota.datasets benchmark --offline --suite player-checkpoint
```

用例集合在 `sources.json` 的 `benchmark_suites` 中按作品 ID 声明。默认的 `basic` 用三层《MagicTowerGame》评测完整通关，`regression` 用五条 Mosaico 开局检查点做回归，`player-checkpoint` 评测《Magic Tower Remake 2》到达 3F。与 `build` 一样可以用 `--seconds` 和 `--width` 指定每个用例的搜索时间预算和束宽，默认分别为 15 秒和 400。

报告以 JSON 写到标准输出，可重定向到文件。每个用例包含作品版本、划分、目标、状态、终局 HP、最低 HP 和耗时。耗时包含求解和回放，源文件下载及解析在计时前完成。`verified` 表示路线达成目标并通过回放，`unsolved` 表示预算内没有找到完整路线，`replay_error` 表示求解器返回的路线未通过回放。所有用例均通过时退出码为 0，否则为 1。

RMXP 报告里的 `solved` 且通过回放对应玩家作品报告的 `verified`，`verify_error` 对应 `replay_error`。两类报告的 `unsolved` 都使用求解器的 `best_near_req` 和 `best_near_hp`，在 RMXP Markdown 里显示为 `near_prog` 和 `near_hp`。进度是该用例目标下已处理的相关事件数。比较版本时，应使用同一批固定用例和相同的 `seconds`、`width`。RMXP 单塔耗时计入搜索，玩家作品基准还计入回放。

### Mosaico 原生回放

这项可选校验需要支持 GCC 风格参数的 C99 编译器。普通 Python 测试和数据集构建可以独立运行。先生成轨迹，再用固定版本的原作引擎逐步对照五条开局路线。首次运行可联网补齐原生回放编译所需的头文件，缓存齐备后可加 `--offline`。

```bash
python3 -B -m mota.datasets build --offline
python3 -B -m mota.datasets.mosaico_native
python3 -B -m mota.datasets.mosaico_native --offline --advanced
```

适配器从固定的 `tower.c` 读取开局属性、怪物数值和金币、楼层缩放与道具增益。原生对照逐步检查位置、HP、攻防、钥匙和金币。旧轨迹省略逐步金币时，对照终局金币。`--advanced` 另外搜索并双重验算到达 7F、8F 的两条路线，限定绕开 6F 商店，8F 只检查落点。两个额外用例独立于默认训练轨迹和开局回归套件。

### 星穹塔开局求解

`star-opening` 使用统一求解器搜索从 1F 新档首次到达 3F 和 5F 的两条研究路线。范围包括固定落点的楼梯、战斗、钥匙门、拾取和 4F 祭坛。祭坛第 `k` 次购买花费 `20 × k²`。此范围关闭与向导对话和主动道具，5F 只检查楼梯落点。

```bash
python3 -B -m mota.datasets build --source startower
python3 -B -m mota.datasets benchmark --offline --suite star-opening
python3 -B -m mota.datasets fetch-candidates --source startower
python3 -B -m mota.datasets.startower_opening_native
```

第一条命令将研究路线写入 `datasets/local/research-trajectories.jsonl`。前两条命令只用 Python 标准库。原生对照需要支持 `--permission` 的 Node.js，逐步核对位置、资源、动作及祭坛费用。缓存齐备后，构建和取样命令均可加 `--offline`。

## 经典版本与 H5 取样

本地取样放在 `local/candidates/`。[候选清单](candidates.json)记录固定版本、文件路径和 SHA-256。以下样例用于研究后续适配，也可以在干净检出中按同一清单重新下载。

```bash
python3 -B -m mota.datasets fetch-candidates
python3 -B -m mota.datasets fetch-candidates --source classic-50 --offline
```

| 样例 | 已取得的数据 | 后续验证 | 来源 |
| --- | --- | --- | --- |
| 经典 24 层重绘版 | `data.js` | 对照重绘版和目标经典版本的关键规则 | [Tiantian-B/mota24](https://github.com/Tiantian-B/mota24/tree/cae37d4050874e29bb4b8cc75f3a3785209dc06f) |
| 经典 50 层 Flash/H5 对照版 | 全楼层静态地图与来源清单 | 脚本、暗墙与事件楼层需要逐条回放对照 | [RainbowLand6/MagicTowerPlus](https://github.com/RainbowLand6/MagicTowerPlus/tree/93f7fcb2f1608043c1a779f0c8bfa0087ec0529d) |
| 新新魔塔网页重制版 | 地图脚本和配置 | 战斗含概率机制，需要支持随机数种子的回放模型 | [Sliccic/magic-tower](https://github.com/Sliccic/magic-tower/tree/4535d1dc2a23ca105a6ce4443fda47e39f79eb71) |
| OneStepToHell | H5 全局配置、怪物表、前五层 | 支持 H5 事件语义后验证通关或明确的楼层目标 | [FishieJ/OneStepToHell](https://github.com/FishieJ/OneStepToHell/tree/6f6a2305a2d08a3cc13b01181c60b43dcacfc945) |
| xphost008 自制魔塔 | 候选缓存保留关卡配置和许可证 | 开局范围已纳入统一数据集，后续楼层待审计 | [xphost008/magic-tower](https://github.com/xphost008/magic-tower/tree/3445fb58a5756a7416ca9f27734d258be53de2b1) |

对 H5 直链或贴吧发布的作品，可在单个文件项中用 `url` 指定 HTTPS 下载地址。`path` 仍指缓存内的相对路径，`sha256` 固定文件内容。作品级 `source_url` 可记录作者发布页，取得文件后可用 `fetch-candidates --offline` 校验缓存。规则审计和路线验算完成后，才将作品加入 `sources.json`。

《5层小塔》《小加点练习小塔》和贴吧参赛作品《万圣夜狂想曲——恶魔舞会》是待取样候选。当前云机请求 H5 和百度魔塔吧返回 HTTP 403。经典 50 层已从公开镜像取得静态地图，镜像的来源清单记录了原站校对路径。[H5《5层小塔》游戏直链](https://h5mota.com/games/wucengxiaota/) · [H5《小加点练习小塔》发布页](https://h5mota.com/tower/?name=jd) · [贴吧发布目录](https://tieba.baidu.com/f/good?cid=0&ie=utf-8&kw=%E9%AD%94%E5%A1%94&pn=150) · [H5 经典 50 层楼层直链](https://h5mota.com/games/51/project/floors/MT1.js) · [新新魔塔战斗规则研究](https://github.com/foolishking2/xinxin_damage)

### 星穹塔原生回放

《星穹塔》另有一条用原生引擎验证的完整路线。固定上游版本校验了 18 个项目文件，官方回放执行 3,779 步到达 50F 并通关，终局 HP 1,241。原生 JSON 的路线在本地缓存的 `local/candidates/startower/project/tests/fixtures/star-route.json`。它包含灼域、传送和消耗品，保留独立格式，适合做跨引擎验证。[lnys/starTower](https://github.com/lnys/starTower/tree/18f81cb67a33767f64254dde1eebfbdf3e5f7a15)

使用支持 `--permission` 的 Node.js 可运行原生回放检查。该路线最低 HP 为 138，8 次灼域合计扣除 900 HP，使用 231 次罗盘和 118 次镜面跃迁。报告逐项校验 8 个原生检查点，其中 5 个也由独立的 Python 规则核对。这些规则使用原生引擎提供的动作前状态和地图信息，计算灼域和药水结算顺序、倍血道具消耗、罗盘着陆和镜面空位限制。完整路线仍由原生引擎执行。

```bash
python3 -B -m mota.datasets fetch-candidates --source startower
python3 -B -m mota.datasets.startower_native
```

## 《绯红编年史》独立关卡与图鉴数据库 (`datasets/scarlet/`)

与 `mota/` 主线玩家作品数据集保持隔离，`datasets/scarlet/` 存放《绯红编年史》（Chronicle of Scarlet）全量 44 个战役（含 6 个挑战模式、21 个主线、16 个支线、7 个主城/枢纽，共 766 个房间）及 8 类完整静态图鉴（怪物 842、技能 365、装备 185、天赋 88、道具 138、配方 174+19、商店 18、等级成长 25）。详细目录结构、分类规则与 JSON 字段语义见 [datasets/scarlet/README.md](scarlet/README.md)。
