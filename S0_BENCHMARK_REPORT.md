# 统一静态求解中间层（StaticTowerIR）回归与 S0 批量实测报告

## 一、 LightQ 基准回归（经 Unified IR 重算与验算）

| 塔 | 目标模式 | 参考最优HP | IR重算HP | 最低HP | 怪/宝石 | 耗时(s) | 独立验算 | 核心战损 |
| :--- | :--- | ---: | ---: | ---: | :---: | ---: | :---: | :--- |
| 尖角塔 (困难) | `full_clear` | 88 | 88 | 21 | 59/24 | 44.4 | PASS | 黑莱姆x7=1649, 尖角莱姆x1=892, 粉莱姆x7=363, 红莱姆x9=244 |
| 死灵之塔 (困难) | `full_clear` | 26 | 26 | 14 | 49/24 | 90.0 | PASS | 雷电法师x1=1380, 青色牙蝠x1=814, 骷髅队长x1=694, 见习法师x9=654 |

## 二、 S0_pure_static 批量转化与求解汇总

- 发现 S0 候选条目：**27**（去重后独立作品：**25**，跳过镜像重复：2）
- 拒绝不支持机制（`UnsupportedTowerError`，如自主移动怪）：**2**
- 成功转为 `StaticTowerIR` 独立塔：**23**（累计解析金币商店：**12**，忽略未支持商店：0）
- **求得完整通关解并通过 Replay Oracle 验算**：**8 / 23**

| 相对路径 | 样板 | 规模 | 初始(HP/攻/防/魔) | 目标模式 | 商店(解析/购) | 地图怪数 | 出塔HP (最低) | 步数/杀怪 | 耗时(s) | 状态 / 战损与审计说明 |
| :--- | :--- | :--- | :--- | :--- | :---: | ---: | :---: | :---: | ---: | :--- |
| `已知作者的魔塔\潜海的喀秋莎 - 单层魔塔四合一\这是魔塔` | `7630_v1` | `micro` | `1000/10/10/0` | `reach_goal` | - | 12 | 620 (620) | 10/3 | 0.0 | **solved**: goal=explicit_boss; shops=0/0; 老怪x1=7110, 小兵x2=270 |
| `已知作者的魔塔\潜海的喀秋莎 - 单层魔塔四合一\这更是魔塔` | `7630_v1` | `micro` | `1000/10/10/0` | `reach_goal` | - | 11 | 1 (1) | 5/1 | 0.0 | **solved**: goal=explicit_boss; shops=0/0; 老怪x1=999 |
| `已知作者的魔塔\641_6700417 - 雨` | `7630_v2` | `micro` | `100/1/0/0` | `reach_goal` | - | 19 | 16 (16) | 38/19 | 0.04 | **solved**: goal=strongest_top_floor; shops=0/0; 骷髅人x1=225, 红色史莱姆x6=48, 绿色史莱姆x8=41 |
| `已知作者的魔塔\大油肉球 - 一个多小时盖的10层塔` | `7630_v1` | `micro` | `1000/10/10/0` | `reach_goal` | 2/0 | 109 | - | - | 15.01 | **unsolved**: goal=explicit_goal, near_prog=66, near_hp=2377, reach_shops=[0], near_stats=19/18/122G |
| `已知作者的魔塔\大油肉球 - 一个多小时盖的10层塔\一个多小时盖的10层塔` | `7630_v1` | `micro` | `1000/10/10/0` | `reach_goal` | 2/0 | 109 | - | - | 0.0 | **duplicate**: 同构镜像于 `已知作者的魔塔\大油肉球 - 一个多小时盖的10层塔` |
| `已知作者的魔塔\641_6700417 - 画屏` | `7630_v2` | `micro` | `1000/10/10/0` | `reach_goal` | - | 21 | - | - | 5.18 | **unsolved**: goal=strongest_top_floor, near_prog=40, near_hp=160 |
| `已知作者的魔塔\潜海的喀秋莎 - 单层魔塔四合一\这也是魔塔` | `7630_v1` | `micro` | `1000/10/10/0` | `reach_goal` | - | 22 | 2730 (860) | 30/12 | 0.01 | **solved**: goal=explicit_boss; shops=0/0; 老怪x1=9840, 魔人:64x2=1242, 死人:16x1=840, 剑逼:128x2=208 |
| `已知作者的魔塔\阻激夹域 - RGB魔塔` | `7630_v2` | `micro` | `1000/10/10/10` | `reach_goal` | - | 26 | 4114 (1000) | 62/13 | 12.71 | **solved**: goal=strongest_top_floor; shops=0/0; 黑魔人x1=1072, 青头怪x2=398, 僵尸剑士x2=334, 卫兵x1=206 |
| `未知作者的魔塔\RGB!` | `7630_v2` | `micro` | `1000/10/10/10` | `reach_goal` | - | 26 | - | - | 0.0 | **duplicate**: 同构镜像于 `已知作者的魔塔\阻激夹域 - RGB魔塔` |
| `已知作者的魔塔\加文斯利 - 杂鱼魔塔` | `7630_v1` | `micro` | `1000/10/10/0` | `reach_goal` | 1/29 | 29 | 6639 (182) | 105/27 | 2.77 | **solved**: goal=explicit_boss; shops=1/0; 购:+1攻x29; 魔神x1=2230, 骑士x1=1738, 高级岩浆骑士x1=1642, 水银法师:64:512x5=1275 |
| `已知作者的魔塔\魔唤天空kmt - 天空魔塔1` | `7630_v1` | `micro` | `200/3/1/0` | `reach_goal` | - | 30 | 1171 (29) | 65/30 | 0.45 | **solved**: goal=explicit_goal; shops=0/0; 平凡小怪x6=171, 巨石魔x1=116, 双剑剑客:128x5=62 |
| `已知作者的魔塔\641_6700417 - 假·小法师之塔` | `7630_v2` | `micro` | `2000/5/5/0` | `reach_goal` | - | 35 | - | - | 0.01 | **unsolved**: goal=strongest_top_floor, near_prog=12, near_hp=116 |
| `已知作者的魔塔\641_6700417 - 勇士中毒死了` | `7630_v2` | `micro` | `100/1/0/0` | `reach_goal` | - | 36 | - | - | 0.02 | **unsolved**: goal=explicit_goal, near_prog=4, near_hp=81 |
| `未知作者的魔塔\魔塔——DJ` | `7630_v2` | `small` | `200/9/5/0` | `reach_goal` | - | 41 | - | - | 10.5 | **unsolved**: goal=strongest_top_floor, near_prog=51, near_hp=317 |
| `已知作者的魔塔\魔唤天空kmt - 天空魔塔2` | `7630_v1` | `small` | `27/7/6/80` | `reach_goal` | - | 43 | 1774 (27) | 116/42 | 0.22 | **solved**: goal=explicit_boss; shops=0/0; 破域邪嶝:16:9960x1=334, 血魔灵:64x2=39 |
| `未知作者的魔塔\死塔` | `7630_v1` | `small` | `100/1/0/0` | `reach_goal` | - | 49 | - | - | 1.62 | **unsolved**: goal=explicit_boss, near_prog=63, near_hp=61 |
| `未知作者的魔塔\超简单魔塔6` | `7630_v1` | `small` | `1000/500/500/10` | `reach_goal` | - | 49 | - | - | 0.01 | **unsolved**: goal=explicit_goal, near_prog=0, near_hp=1000 |
| `未知作者的魔塔\小塔` | `7630_v2` | `small` | `1000/10/10/0` | `reach_goal` | - | 57 | - | - | 10.51 | **unsolved**: goal=strongest_top_floor, near_prog=83, near_hp=40 |
| `未知作者的魔塔\动作类魔塔` | `7630_v1` | `small` | `-` | `-` | - | 0 | - | - | 0.0 | **unsupported**: No monsters or goal events extracted from 魔塔大集合\魔塔大集合2019\未知作者的魔塔\动作类魔塔 |
| `已知作者的魔塔\结界卫兵 - 雪山魔塔` | `7630_v1` | `small` | `1000/5/5/0` | `reach_goal` | 2/0 | 93 | - | - | 15.0 | **unsolved**: goal=explicit_goal, near_prog=132, near_hp=1341, reach_shops=[0, 1], near_stats=69/51/271G |
| `未知作者的魔塔\小亮闯魔塔` | `7630_v1` | `small` | `1000/10/10/0` | `reach_goal` | 1/0 | 97 | - | - | 7.34 | **unsolved**: goal=explicit_goal, near_prog=66, near_hp=25, reach_shops=[0], near_stats=32/27/79G, ign_lv=4 |
| `未知作者的魔塔\逃出魔塔` | `7630_v1` | `small` | `1000/10/10/0` | `reach_goal` | 2/0 | 99 | - | - | 3.02 | **unsolved**: goal=explicit_goal, near_prog=50, near_hp=1292, reach_shops=[0, 1], near_stats=30/30/23G, ign_lv=9 |
| `已知作者的魔塔\笑傲魔塔 - 狩猎：百怪之塔` | `7630_v2` | `small` | `1/0/0/0` | `full_clear` | - | 101 | - | - | 0.87 | **unsolved**: goal=explicit_goal, near_prog=0, near_hp=1 |
| `未知作者的魔塔\风雨魔塔2` | `7630_v1` | `medium` | `1000/10/10/0` | `reach_goal` | 2/0 | 126 | - | - | 15.0 | **unsolved**: goal=explicit_goal, near_prog=84, near_hp=844, reach_shops=[0], near_stats=28/28/175G |
| `未知作者的魔塔\雪莲魔塔` | `7630_v1` | `medium` | `1000/10/10/0` | `reach_goal` | 2/0 | 130 | - | - | 15.02 | **unsolved**: goal=explicit_boss, near_prog=84, near_hp=997, reach_shops=[0, 1], near_stats=43/28/44G |
| `已知作者的魔塔\鑿嘂鵽 - 魔魔塔塔我的家` | `7630_v1` | `medium` | `10/1/1/1` | `reach_goal` | - | 132 | - | - | 10.54 | **unsolved**: goal=explicit_goal, near_prog=72, near_hp=819 |
| `未知作者的魔塔\魔塔躲避战` | `7630_v1` | `medium` | `-` | `-` | - | 0 | - | - | 0.0 | **unsupported**: Tower contains autonomous moving events |

## 三、 未解或拒绝详情分析

- `已知作者的魔塔\大油肉球 - 一个多小时盖的10层塔` (`unsolved`): goal=explicit_goal, near_prog=66, near_hp=2377, reach_shops=[0], near_stats=19/18/122G
- `已知作者的魔塔\641_6700417 - 画屏` (`unsolved`): goal=strongest_top_floor, near_prog=40, near_hp=160
- `已知作者的魔塔\641_6700417 - 假·小法师之塔` (`unsolved`): goal=strongest_top_floor, near_prog=12, near_hp=116
- `已知作者的魔塔\641_6700417 - 勇士中毒死了` (`unsolved`): goal=explicit_goal, near_prog=4, near_hp=81
- `未知作者的魔塔\魔塔——DJ` (`unsolved`): goal=strongest_top_floor, near_prog=51, near_hp=317
- `未知作者的魔塔\死塔` (`unsolved`): goal=explicit_boss, near_prog=63, near_hp=61
- `未知作者的魔塔\超简单魔塔6` (`unsolved`): goal=explicit_goal, near_prog=0, near_hp=1000
- `未知作者的魔塔\小塔` (`unsolved`): goal=strongest_top_floor, near_prog=83, near_hp=40
- `已知作者的魔塔\结界卫兵 - 雪山魔塔` (`unsolved`): goal=explicit_goal, near_prog=132, near_hp=1341, reach_shops=[0, 1], near_stats=69/51/271G
- `未知作者的魔塔\小亮闯魔塔` (`unsolved`): goal=explicit_goal, near_prog=66, near_hp=25, reach_shops=[0], near_stats=32/27/79G, ign_lv=4
- `未知作者的魔塔\逃出魔塔` (`unsolved`): goal=explicit_goal, near_prog=50, near_hp=1292, reach_shops=[0, 1], near_stats=30/30/23G, ign_lv=9
- `已知作者的魔塔\笑傲魔塔 - 狩猎：百怪之塔` (`unsolved`): goal=explicit_goal, near_prog=0, near_hp=1
- `未知作者的魔塔\风雨魔塔2` (`unsolved`): goal=explicit_goal, near_prog=84, near_hp=844, reach_shops=[0], near_stats=28/28/175G
- `未知作者的魔塔\雪莲魔塔` (`unsolved`): goal=explicit_boss, near_prog=84, near_hp=997, reach_shops=[0, 1], near_stats=43/28/44G
- `已知作者的魔塔\鑿嘂鵽 - 魔魔塔塔我的家` (`unsolved`): goal=explicit_goal, near_prog=72, near_hp=819
- `未知作者的魔塔\动作类魔塔` (`unsupported`): No monsters or goal events extracted from 魔塔大集合\魔塔大集合2019\未知作者的魔塔\动作类魔塔
- `未知作者的魔塔\魔塔躲避战` (`unsupported`): Tower contains autonomous moving events
