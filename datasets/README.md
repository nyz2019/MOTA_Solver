# 玩家作品数据集

`sources.json` 固定每部作品的版本、文件哈希、导入适配器、授权信息和数据划分。本地下载与生成结果放在 `local/`。导入器只读取地图和规则数据，构建时无需启动原作。

| 作品 | 范围 | 划分 | 来源 |
| --- | --- | --- | --- |
| Mosaico Magic Tower | 从新档 1F 到达 2F、3F、4F、5F、6F 的五条路线 | train | [Ponkan 的 50 层原创作品，MIT](https://github.com/Wzdhehe/mosaico-magic-tower/tree/54ab5824eb3c7115999d508fa57c0b6dd903c1d0) |
| MagicTowerGame | 三层完整通关，包含战斗、钥匙、门和购买 | test | [GaoDeBuChou 的三层作品，Unlicense](https://github.com/GaoDeBuChou/MagicTowerGame/tree/2b1dc7b8e16e7cce4e99553d0bff0d6f995f3c0f) |

划分按作品，而非楼层或路线。Mosaico 的开局样本存在前缀重叠。更高楼层的动态任务、机关和传送需要单独审计。两个来源是面向管线和回归的起点。

## 生成和使用

```bash
python3 -B -m mota.datasets list
python3 -B -m mota.datasets build --output datasets/local/trajectories.jsonl
python3 -B -m mota.datasets build --offline
```

`--source` 可以重复指定作品，`--seconds` 和 `--width` 控制每条路线的搜索预算。只有全部选中样本都找到完整路线且通过回放验算时，才会替换输出。限时搜索的具体路线可能随预算或机器性能变化。

每行 JSON 包含以下字段。

- `work` 对应作品 ID、固定版本、来源仓库和划分。可用作品 ID 回查 `sources.json` 并从相同源文件恢复地图输入。
- `tower` 包含案例范围、起始状态、目标事件和终止位置。游戏直接弹出胜利状态时，终止位置可以是 IR 的哨兵坐标。
- `label` 包含通关及最低 HP、终局金币、事件统计和路线。路线沿用 Replay Oracle 的字段名。每条记录包含步行列表、接触方向、事件坐标和结算状态，商店记录还包含选项索引。
- `search` 记录搜索时间预算和束宽。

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
| xphost008 自制魔塔 | 关卡配置与许可证 | 部分楼层是占位，特殊门和伤害取整需单独适配 | [xphost008/magic-tower](https://github.com/xphost008/magic-tower/tree/3445fb58a5756a7416ca9f27734d258be53de2b1) |

H5 专站有直链时，可以逐部取地图和规则文件，并固定文件哈希。当前云机请求专站直链和百度魔塔吧均被网络代理拦截。经典 50 层已从公开镜像取得静态地图，镜像的来源清单记录了原站校对路径。[H5 经典 50 层楼层直链](https://h5mota.com/games/51/project/floors/MT1.js) · [百度魔塔吧](https://tieba.baidu.com/f?kw=%E9%AD%94%E5%A1%94) · [新新魔塔战斗规则研究](https://github.com/foolishking2/xinxin_damage)

### 星穹塔原生回放

《星穹塔》另有一条用原生引擎验证的完整路线。固定上游版本校验了 18 个项目文件，官方回放执行 3,779 步到达 50F 并通关，终局 HP 1,241。原生 JSON 的路线在本地缓存的 `local/candidates/startower/project/tests/fixtures/star-route.json`。它包含灼域、传送和消耗品，保留独立格式，适合做跨引擎验证。[lnys/starTower](https://github.com/lnys/starTower/tree/18f81cb67a33767f64254dde1eebfbdf3e5f7a15)

使用支持 `--permission` 的 Node.js 可运行上游回放检查。

```bash
cd datasets/local/candidates/startower
node --permission --allow-fs-read="$PWD/project" project/tests/star-replay.mjs
```
