# 第一阶段金币商店（Phase 1 Gold Shop）回归与专项实测报告

## 一、 LightQ 基准回归（经 Unified IR 重算与验算）

| 塔 | 目标模式 | 参考最优HP | IR重算HP | 最低HP | 怪/宝石 | 耗时(s) | 独立验算 | 核心战损 |
| :--- | :--- | ---: | ---: | ---: | :---: | ---: | :---: | :--- |
| 尖角塔 (困难) | `full_clear` | 88 | 88 | 21 | 59/24 | 44.4 | PASS | 黑莱姆x7=1649, 尖角莱姆x1=892, 粉莱姆x7=363, 红莱姆x9=244 |
| 死灵之塔 (困难) | `full_clear` | 26 | 26 | 14 | 49/24 | 90.0 | PASS | 雷电法师x1=1380, 青色牙蝠x1=814, 骷髅队长x1=694, 见习法师x9=654 |

## 二、 S0 独立商店塔专项汇总

- 覆盖 S0 独立商店塔：**7**（商店解析 100%，`ignored_shops = 0`）
- 完整通关并经 Replay Oracle 验算：**1 / 7**

| 相对路径 | 商店数/机制 | 初始(HP/攻/防/魔) | 状态 | 出塔HP (最低) | 商店购买明细 | 耗时(s) | 审计 / 战损说明 |
| :--- | :---: | :--- | :---: | :---: | :--- | ---: | :--- |
| `已知作者的魔塔\大油肉球 - 一个多小时盖的10层塔` | 2 (`fixed`) | `1000/10/10/0` | **unsolved** | - | - | 15.0 | goal=explicit_goal, near_prog=68, near_hp=2382, reach_shops=[0], near_stats=19/18/130G |
| `已知作者的魔塔\加文斯利 - 杂鱼魔塔` | 1 (`fixed`) | `1000/10/10/0` | **solved** (PASS) | 6639 (182) | +1攻x29 | 2.87 | goal=explicit_boss; shops=1/0; 购:+1攻x29; 魔神x1=2230, 骑士x1=1738, 高级岩浆骑士x1=1642, 水银法师:64:512x5=1275 |
| `已知作者的魔塔\结界卫兵 - 雪山魔塔` | 2 (`fixed+key`) | `1000/5/5/0` | **unsolved** | - | - | 15.0 | goal=explicit_goal, near_prog=132, near_hp=1341, reach_shops=[0, 1], near_stats=69/51/271G |
| `未知作者的魔塔\小亮闯魔塔` | 1 (`fixed`) | `1000/10/10/0` | **unsolved** | - | - | 7.46 | goal=explicit_goal, near_prog=66, near_hp=25, reach_shops=[0], near_stats=32/27/79G, ign_lv=4 |
| `未知作者的魔塔\逃出魔塔` | 2 (`fixed+key`) | `1000/10/10/0` | **unsolved** | - | - | 2.58 | goal=explicit_goal, near_prog=50, near_hp=1292, reach_shops=[0, 1], near_stats=30/30/23G, ign_lv=9 |
| `未知作者的魔塔\风雨魔塔2` | 2 (`fixed`) | `1000/10/10/0` | **unsolved** | - | - | 15.0 | goal=explicit_goal, near_prog=95, near_hp=917, reach_shops=[0], near_stats=32/30/173G |
| `未知作者的魔塔\雪莲魔塔` | 2 (`fixed+key`) | `1000/10/10/0` | **unsolved** | - | - | 15.0 | goal=explicit_boss, near_prog=94, near_hp=922, reach_shops=[0, 1], near_stats=39/30/154G |

## 三、 S1 典型金币商店塔抽样（覆盖二次递增 `CE 14` / 手写定额与线性 / 钥匙商店）

- 覆盖 S1 抽样：**11**，完整通关并经 Replay Oracle 验算：**2 / 11**

| 相对路径 | 商店数/机制 | 初始(HP/攻/防/魔) | 状态 | 出塔HP (最低) | 商店购买明细 | 耗时(s) | 审计 / 战损与阻塞机制 |
| :--- | :---: | :--- | :---: | :---: | :--- | ---: | :--- |
| `未知作者的魔塔\魔界迷踪1.1` | 1 (`quadratic`) | `10000/3000/1000/100` | **solved** (PASS) | 13400 (10000) | +400血x2 | 0.12 | goal=strongest_top_floor; shops=1/0; 购:+400血x2 |
| `已知作者的魔塔\地獄魔魂 - 诡计魔塔（陷阱魔塔）` | 1 (`fixed+key`) | `2000/20/20/20` | **solved** (PASS) | 2000 (2000) | - | 0.06 | goal=explicit_goal; shops=1/0 |
| `已知作者的魔塔\挖出兔宝宝 - 拯救小明` | 2 (`fixed+key`) | `1000/10/10/0` | **unsolved** | - | - | 14.7 | goal=explicit_goal, near_prog=75, near_hp=196, reach_shops=[0, 1], near_stats=40/19/18G |
| `已知作者的魔塔\结界卫兵 - 结界卫兵拯救神隐之风` | 3 (`fixed+key`) | `1000/10/10/0` | **unsolved** | - | - | 14.7 | goal=explicit_boss, near_prog=100, near_hp=792, reach_shops=[0, 1], near_stats=62/57/43G, shops_ignored=1 |
| `已知作者的魔塔\逆徊十六天 - ETD改塔v1.0（红海）` | 3 (`fixed+key`) | `500/15/10/0` | **unsolved** | - | - | 15.04 | goal=strongest_top_floor, near_prog=76, near_hp=9652, reach_shops=[0, 1, 2], near_stats=126/115/19G |
| `已知作者的魔塔\魔羊羊1 - 兔魔塔\魔羊羊1 - 兔魔塔` | 1 (`linear`) | `100/1/1/0` | **unsolved** | - | - | 15.02 | goal=strongest_top_floor, near_prog=52, near_hp=325, reach_shops=[0], near_stats=6/5/69G, dw=1 |
| `已知作者的魔塔\数码宝贝51 - 魔塔水潭` | 2 (`fixed+quadratic`) | `1000/12/12/10` | **unsolved** | - | - | 15.01 | goal=explicit_goal, near_prog=124, near_hp=5191, reach_shops=[0], near_stats=54/60/92G, dw=7 |
| `已知作者的魔塔\红魔圣帝 - 七彩vs中级` | 1 (`quadratic`) | `500/200/100/1000` | **unsolved** | - | - | 15.03 | goal=strongest_top_floor, near_prog=90, near_hp=4025, reach_shops=[], near_stats=207/110/231G, dw=3 |
| `未知作者的魔塔\AA魔塔10层正式版` | 3 (`fixed+key`) | `1000/10/10/0` | **unsolved** | - | - | 14.7 | goal=explicit_goal, near_prog=92, near_hp=544, reach_shops=[0, 1], near_stats=52/42/12G, ign_lv=8 |
| `未知作者的魔塔\寻死之路` | 1 (`fixed+key`) | `1000/10/10/10` | **unsolved** | - | - | 8.82 | goal=explicit_goal, near_prog=176, near_hp=181258, reach_shops=[], near_stats=226/246/244G |
| `已知作者的魔塔\herbsmog - 魔塔——恶魔刀锋10层测试版` | 2 (`fixed+quadratic+key`) | `1000/10/10/0` | **unsolved** | - | - | 4.79 | goal=strongest_top_floor, near_prog=33, near_hp=52, reach_shops=[], near_stats=12/20/37G, dw=11 |

## 四、 未解样本诊断（不引入 Phase 2 机制前提下的诚实边界）

- `已知作者的魔塔\大油肉球 - 一个多小时盖的10层塔` (`fixed`): goal=explicit_goal, near_prog=68, near_hp=2382, reach_shops=[0], near_stats=19/18/130G
- `已知作者的魔塔\结界卫兵 - 雪山魔塔` (`fixed+key`): goal=explicit_goal, near_prog=132, near_hp=1341, reach_shops=[0, 1], near_stats=69/51/271G
- `未知作者的魔塔\小亮闯魔塔` (`fixed`): goal=explicit_goal, near_prog=66, near_hp=25, reach_shops=[0], near_stats=32/27/79G, ign_lv=4
- `未知作者的魔塔\逃出魔塔` (`fixed+key`): goal=explicit_goal, near_prog=50, near_hp=1292, reach_shops=[0, 1], near_stats=30/30/23G, ign_lv=9
- `未知作者的魔塔\风雨魔塔2` (`fixed`): goal=explicit_goal, near_prog=95, near_hp=917, reach_shops=[0], near_stats=32/30/173G
- `未知作者的魔塔\雪莲魔塔` (`fixed+key`): goal=explicit_boss, near_prog=94, near_hp=922, reach_shops=[0, 1], near_stats=39/30/154G
- `已知作者的魔塔\挖出兔宝宝 - 拯救小明` (`fixed+key`): goal=explicit_goal, near_prog=75, near_hp=196, reach_shops=[0, 1], near_stats=40/19/18G
- `已知作者的魔塔\结界卫兵 - 结界卫兵拯救神隐之风` (`fixed+key`): goal=explicit_boss, near_prog=100, near_hp=792, reach_shops=[0, 1], near_stats=62/57/43G, shops_ignored=1
- `已知作者的魔塔\逆徊十六天 - ETD改塔v1.0（红海）` (`fixed+key`): goal=strongest_top_floor, near_prog=76, near_hp=9652, reach_shops=[0, 1, 2], near_stats=126/115/19G
- `已知作者的魔塔\魔羊羊1 - 兔魔塔\魔羊羊1 - 兔魔塔` (`linear`): goal=strongest_top_floor, near_prog=52, near_hp=325, reach_shops=[0], near_stats=6/5/69G, dw=1
- `已知作者的魔塔\数码宝贝51 - 魔塔水潭` (`fixed+quadratic`): goal=explicit_goal, near_prog=124, near_hp=5191, reach_shops=[0], near_stats=54/60/92G, dw=7
- `已知作者的魔塔\红魔圣帝 - 七彩vs中级` (`quadratic`): goal=strongest_top_floor, near_prog=90, near_hp=4025, reach_shops=[], near_stats=207/110/231G, dw=3
- `未知作者的魔塔\AA魔塔10层正式版` (`fixed+key`): goal=explicit_goal, near_prog=92, near_hp=544, reach_shops=[0, 1], near_stats=52/42/12G, ign_lv=8
- `未知作者的魔塔\寻死之路` (`fixed+key`): goal=explicit_goal, near_prog=176, near_hp=181258, reach_shops=[], near_stats=226/246/244G
- `已知作者的魔塔\herbsmog - 魔塔——恶魔刀锋10层测试版` (`fixed+quadratic+key`): goal=strongest_top_floor, near_prog=33, near_hp=52, reach_shops=[], near_stats=12/20/37G, dw=11
