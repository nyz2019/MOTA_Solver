# 金币与 EXP 商店回归与专项实测报告

## 一、 LightQ 基准回归（经 Unified IR 重算与验算）

| 塔 | 目标模式 | 参考最优HP | IR重算HP | 最低HP | 怪/宝石 | 耗时(s) | 独立验算 | 核心战损 |
| :--- | :--- | ---: | ---: | ---: | :---: | ---: | :---: | :--- |
| 尖角塔 (困难) | `full_clear` | 88 | 88 | 21 | 59/24 | 60.03 | PASS | 黑莱姆x7=1649, 尖角莱姆x1=892, 粉莱姆x7=363, 红莱姆x9=244 |
| 死灵之塔 (困难) | `full_clear` | 26 | 26 | 14 | 49/24 | 90.0 | PASS | 雷电法师x1=1380, 青色牙蝠x1=814, 骷髅队长x1=694, 见习法师x9=654 |

## 二、 S0 独立商店塔专项汇总

- 覆盖 S0 独立商店塔 **6**
- 历史基线（完整通关／原分母） **1/7**
- 分诊后完整通关且回放验算／有效静态塔 **1 / 6**
- EXP 店／收费门／开放纯装饰暗墙合计 **0/0/0**

| 相对路径 | 商店数/机制 | EXP店/收费门/开放暗墙 | 初始(HP/攻/防/魔) | 状态 | 出塔HP (最低) | 商店购买明细 | 耗时(s) | 审计 / 战损说明 |
| :--- | :---: | :---: | :--- | :---: | :---: | :--- | ---: | :--- |
| `已知作者的魔塔\加文斯利 - 杂鱼魔塔` | 1 (`gold/fixed`) | 0/0/0 | `1000/10/10/0` | **solved** (PASS) | 6639 (182) | +1攻x29 | 4.96 | goal=explicit_boss; shops=1/0; 购:+1攻x29; 魔神x1=2230, 骑士x1=1738, 高级岩浆骑士x1=1642, 水银法师:64:512x5=1275 |
| `已知作者的魔塔\结界卫兵 - 雪山魔塔` | 2 (`gold/fixed+key`) | 0/0/0 | `1000/5/5/0` | **unsolved** | - | - | 15.01 | goal=explicit_goal, near_prog=107, near_hp=1644, reach_shops=[0, 1], near_stats=61/45/172G/0XP |
| `未知作者的魔塔\小亮闯魔塔` | 2 (`gold/fixed+lp/fixed`) | 0/0/0 | `1000/10/10/0` | **unsolved** | - | - | 15.01 | goal=explicit_goal, near_prog=72, near_hp=1461, reach_shops=[1], near_stats=31/36/225G/0XP |
| `未知作者的魔塔\逃出魔塔` | 3 (`gold/fixed+lp/fixed+key`) | 0/0/0 | `1000/10/10/0` | **unsolved** | - | - | 15.02 | goal=explicit_goal, near_prog=132, near_hp=308, reach_shops=[0, 1, 2], near_stats=91/76/259G/0XP |
| `未知作者的魔塔\风雨魔塔2` | 2 (`gold/fixed`) | 0/0/0 | `1000/10/10/0` | **unsolved** | - | - | 15.01 | goal=explicit_goal, near_prog=73, near_hp=636, reach_shops=[0], near_stats=28/18/99G/0XP |
| `未知作者的魔塔\雪莲魔塔` | 2 (`gold/fixed+key`) | 0/0/0 | `1000/10/10/0` | **unsolved** | - | - | 15.01 | goal=explicit_boss, near_prog=69, near_hp=778, reach_shops=[0, 1], near_stats=35/26/58G/0XP |

## 三、 S1 典型商店塔抽样

- 覆盖 S1 抽样 **11**
- 历史基线（完整通关／原分母） **2/11**
- 分诊后完整通关且回放验算／有效静态塔 **2 / 9**
- EXP 店／收费门／开放纯装饰暗墙合计 **5/1/7**

| 相对路径 | 商店数/机制 | EXP店/收费门/开放暗墙 | 初始(HP/攻/防/魔) | 状态 | 出塔HP (最低) | 商店购买明细 | 耗时(s) | 审计 / 战损与阻塞机制 |
| :--- | :---: | :---: | :--- | :---: | :---: | :--- | ---: | :--- |
| `未知作者的魔塔\魔界迷踪1.1` | 1 (`gold/quadratic`) | 0/0/0 | `10000/3000/1000/100` | **solved** (PASS) | 13400 (10000) | +400血x2 | 0.17 | goal=strongest_top_floor; shops=1/0; 购:+400血x2 |
| `已知作者的魔塔\地獄魔魂 - 诡计魔塔（陷阱魔塔）` | 1 (`gold/fixed+key`) | 0/0/0 | `2000/20/20/20` | **solved** (PASS) | 2000 (2000) | - | 0.05 | goal=explicit_goal; shops=1/0 |
| `已知作者的魔塔\挖出兔宝宝 - 拯救小明` | 3 (`gold/fixed+xp/fixed+key`) | 1/0/0 | `1000/10/10/0` | **unsolved** | - | - | 15.0 | goal=explicit_goal, near_prog=62, near_hp=603, reach_shops=[0, 2], near_stats=39/30/44G/43XP |
| `已知作者的魔塔\结界卫兵 - 结界卫兵拯救神隐之风` | 5 (`gold/fixed+xp/fixed+key`) | 2/1/0 | `1000/10/10/0` | **unsolved** | - | - | 15.0 | goal=explicit_boss, near_prog=65, near_hp=1434, reach_shops=[0], near_stats=42/39/70G/135XP |
| `已知作者的魔塔\逆徊十六天 - ETD改塔v1.0（红海）` | 3 (`gold/fixed+key`) | 0/0/0 | `500/15/10/0` | **unsolved** | - | - | 15.11 | goal=strongest_top_floor, near_prog=73, near_hp=9300, reach_shops=[0, 1, 2], near_stats=123/112/18G/0XP |
| `已知作者的魔塔\魔羊羊1 - 兔魔塔\魔羊羊1 - 兔魔塔` | 1 (`gold/linear`) | 0/0/0 | `100/1/1/0` | **unsolved** | - | - | 15.02 | goal=strongest_top_floor, near_prog=50, near_hp=326, reach_shops=[0], near_stats=6/5/66G/66XP, dw=1 |
| `已知作者的魔塔\数码宝贝51 - 魔塔水潭` | 2 (`gold/fixed+gold/quadratic`) | 0/0/7 | `1000/12/12/10` | **unsolved** | - | - | 15.0 | goal=explicit_goal, near_prog=82, near_hp=3312, reach_shops=[0], near_stats=41/45/23G/40XP, dw=7 |
| `已知作者的魔塔\红魔圣帝 - 七彩vs中级` | 1 (`gold/quadratic`) | 0/0/0 | `500/200/100/1000` | **unsolved** | - | - | 15.06 | goal=strongest_top_floor, near_prog=83, near_hp=3350, reach_shops=[], near_stats=207/112/215G/62XP, dw=3 |
| `未知作者的魔塔\AA魔塔10层正式版` | 6 (`gold/fixed+lp/fixed+xp/fixed+key`) | 2/0/0 | `1000/10/10/0` | **unsolved** | - | - | 15.01 | goal=explicit_goal, near_prog=55, near_hp=1083, reach_shops=[0, 2, 5], near_stats=26/35/115G/12XP |
| `未知作者的魔塔\寻死之路` | 0 (`-`) | 0/0/0 | `-` | **unsupported** | - | - | 0.0 | Non-standard tower gimmick: forced_death_objective |
| `已知作者的魔塔\herbsmog - 魔塔——恶魔刀锋10层测试版` | 2 (`gold/fixed+gold/quadratic+key`) | 0/0/0 | `1000/10/10/0` | **invalid_static** | - | - | 0.0 | health_check:goal_unreachable |

## 四、 未解与分诊详情

- `已知作者的魔塔\结界卫兵 - 雪山魔塔` (`unsolved`, `gold/fixed+key`): goal=explicit_goal, near_prog=107, near_hp=1644, reach_shops=[0, 1], near_stats=61/45/172G/0XP
- `未知作者的魔塔\小亮闯魔塔` (`unsolved`, `gold/fixed+lp/fixed`): goal=explicit_goal, near_prog=72, near_hp=1461, reach_shops=[1], near_stats=31/36/225G/0XP
- `未知作者的魔塔\逃出魔塔` (`unsolved`, `gold/fixed+lp/fixed+key`): goal=explicit_goal, near_prog=132, near_hp=308, reach_shops=[0, 1, 2], near_stats=91/76/259G/0XP
- `未知作者的魔塔\风雨魔塔2` (`unsolved`, `gold/fixed`): goal=explicit_goal, near_prog=73, near_hp=636, reach_shops=[0], near_stats=28/18/99G/0XP
- `未知作者的魔塔\雪莲魔塔` (`unsolved`, `gold/fixed+key`): goal=explicit_boss, near_prog=69, near_hp=778, reach_shops=[0, 1], near_stats=35/26/58G/0XP
- `已知作者的魔塔\挖出兔宝宝 - 拯救小明` (`unsolved`, `gold/fixed+xp/fixed+key`): goal=explicit_goal, near_prog=62, near_hp=603, reach_shops=[0, 2], near_stats=39/30/44G/43XP
- `已知作者的魔塔\结界卫兵 - 结界卫兵拯救神隐之风` (`unsolved`, `gold/fixed+xp/fixed+key`): goal=explicit_boss, near_prog=65, near_hp=1434, reach_shops=[0], near_stats=42/39/70G/135XP
- `已知作者的魔塔\逆徊十六天 - ETD改塔v1.0（红海）` (`unsolved`, `gold/fixed+key`): goal=strongest_top_floor, near_prog=73, near_hp=9300, reach_shops=[0, 1, 2], near_stats=123/112/18G/0XP
- `已知作者的魔塔\魔羊羊1 - 兔魔塔\魔羊羊1 - 兔魔塔` (`unsolved`, `gold/linear`): goal=strongest_top_floor, near_prog=50, near_hp=326, reach_shops=[0], near_stats=6/5/66G/66XP, dw=1
- `已知作者的魔塔\数码宝贝51 - 魔塔水潭` (`unsolved`, `gold/fixed+gold/quadratic`): goal=explicit_goal, near_prog=82, near_hp=3312, reach_shops=[0], near_stats=41/45/23G/40XP, dw=7
- `已知作者的魔塔\红魔圣帝 - 七彩vs中级` (`unsolved`, `gold/quadratic`): goal=strongest_top_floor, near_prog=83, near_hp=3350, reach_shops=[], near_stats=207/112/215G/62XP, dw=3
- `未知作者的魔塔\AA魔塔10层正式版` (`unsolved`, `gold/fixed+lp/fixed+xp/fixed+key`): goal=explicit_goal, near_prog=55, near_hp=1083, reach_shops=[0, 2, 5], near_stats=26/35/115G/12XP
- `未知作者的魔塔\寻死之路` (`unsupported`, `-`): Non-standard tower gimmick: forced_death_objective
- `已知作者的魔塔\herbsmog - 魔塔——恶魔刀锋10层测试版` (`invalid_static`, `gold/fixed+gold/quadratic+key`): health_check:goal_unreachable
