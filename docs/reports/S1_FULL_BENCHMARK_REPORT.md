# RMXP S1 全量静态塔批量实测与阻塞归因报告

## 一、 总览

- 每塔搜索预算：`seconds=15`、`width=300`，全量通过路线均经 `verify_records(..., require_economy=True)` 校验。
- S1 候选条目：**62**（去重后独立作品：**58**，同构重复：4）
- 不支持 / 解析失败：**3** `unsupported` + **0** `parse_error`
- 成功转入 `StaticTowerIR` 独立塔：**55**（有效静态塔 **45**，`invalid_static` **10**）
- **完整通关且独立回放验算通过／有效静态塔：`37 / 45`**（占比 **82.2%**）
- EXP 店／收费门／开放纯装饰暗墙累计解析：**13/0/184**

## 二、 按规模分层汇总

| 规模 | 候选数 | 独立塔 | `unsupported` | `invalid_static` | 有效静态塔 | 通关且验算 PASS | 有效通过率 |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `micro` | 9 | 9 | 0 | 1 | 8 | **8** | 100.0% |
| `small` | 24 | 21 | 1 | 3 | 17 | **15** | 88.2% |
| `medium` | 21 | 21 | 1 | 4 | 16 | **13** | 81.2% |
| `large` | 8 | 7 | 1 | 2 | 4 | **1** | 25.0% |

## 三、 未解与阻塞原因聚类

- 状态分布：`{'solved': 37, 'invalid_static': 10, 'unsolved': 8, 'unsupported': 3}`
- `invalid_static` 分布：`{'health_check:boss_unbreakable': 2, 'health_check:goal_unreachable': 8}`
- `unsupported` 分布：`{'Tower contains autonomous moving events': 3}`
- `unsolved` 主因聚类：`{'shops_ignored': 2, 'search_or_budget': 2, 'ignored_level_items': 1, 'unparsed_dark_walls': 3}`

## 四、 逐塔明细

| 相对路径 | 规模 | 地图怪 | 商店 | 初始(HP/攻/防/魔) | 状态 | 出塔HP (最低) | 耗时(s) | 说明 / 阻塞摘要 |
| :--- | :--- | ---: | ---: | :--- | :---: | :---: | ---: | :--- |
| `已知作者的魔塔/潜海的喀秋莎 - 单层魔塔四合一/这是魔塔` | `micro` | 12 | 0 | `1000/10/10/0` | **solved** (PASS) | 620 (620) | 0.0 | goal=explicit_boss; shops=0/0; 老怪x1=7110, 小兵x2=270 |
| `已知作者的魔塔/潜海的喀秋莎 - 单层魔塔四合一/这更是魔塔` | `micro` | 11 | 0 | `1000/10/10/0` | **solved** (PASS) | 1 (1) | 0.0 | goal=explicit_boss; shops=0/0; 老怪x1=999 |
| `已知作者的魔塔/谁是维生素 - 东方红魔塔完成版` | `micro` | 14 | 0 | `1000/10/10/1` | **invalid_static** | - | 0.0 | health_check:boss_unbreakable |
| `已知作者的魔塔/潜海的喀秋莎 - 单层魔塔四合一/这也是魔塔` | `micro` | 22 | 0 | `1000/10/10/0` | **solved** (PASS) | 510 (510) | 0.01 | goal=explicit_boss; shops=0/0; 老怪x1=9840, 魔人:64x2=2184, 死人:16x1=960, 十字:8x2=950 |
| `已知作者的魔塔/魔ァ魂 - 侦途/魔ァ魂 - 侦途第5集` | `micro` | 22 | 1 | `1000/10/10/10` | **solved** (PASS) | 276 (276) | 0.9 | goal=strongest_top_floor; shops=1/0; 购:+1攻x12; 灵魂武士x1=1403, 中咒剑兵:128x2=962, 双手剑兵x2=570, 机甲卫士x1=485 |
| `已知作者的魔塔/冷笑灬红颜 - 休闲单层` | `micro` | 25 | 0 | `1000/10/10/0` | **solved** (PASS) | 118 (118) | 0.24 | goal=boss_name; shops=0/0; BOSS球x1=430, 黑魔球x2=430, 小法师x3=304, 小守卫x1=287 |
| `已知作者的魔塔/Joey·Cooper - 小破孩历险记I` | `micro` | 26 | 1 | `500/5/0/0` | **solved** (PASS) | 2447 (158) | 0.44 | goal=strongest_top_floor; shops=1/0; 购:+100血x9, 钥匙x1; 黑色粘液x8=1200, 紅色粘液x5=694, 青色粘液x3=396, 绿色粘液x7=318 |
| `未知作者的魔塔/魔界迷踪1.1` | `micro` | 27 | 1 | `10000/3000/1000/100` | **solved** (PASS) | 13400 (10000) | 0.07 | goal=strongest_top_floor; shops=1/0; 购:+400血x2 |
| `未知作者的魔塔/不知名的魔塔` | `micro` | 38 | 0 | `10000/200/200/0` | **solved** (PASS) | 43176 (10000) | 0.09 | goal=strongest_top_floor; shops=0/0; 蓝天守卫:128x6=68996, 树木守卫:128x5=35312, 考验者小白:16x1=27180, 大地守卫:64x4=24630 |
| `已知作者的魔塔/manana520 - 七层超级简单塔` | `small` | 47 | 0 | `175/0/0/0` | **solved** (PASS) | 797 (44) | 1.75 | goal=explicit_goal; shops=0/0; 史莱姆王x1=675, 初级法师x11=490, 卫兵x3=229, 骷髅x1=225 |
| `未知作者的魔塔/160之塔（宝霞改）` | `small` | 53 | 0 | `160/1/0/0` | **unsolved** | - | 0.08 | goal=strongest_top_floor, near_prog=41, near_hp=173, shops_ignored=2, dw=2 |
| `已知作者的魔塔/反逆衔尾蛇 - 接龙之塔 第一棒` | `small` | 58 | 0 | `100/2/0/0` | **solved** (PASS) | 167 (9) | 1.26 | goal=strongest_top_floor; shops=0/0; 史莱姆王x1=547, 青史莱姆x9=193, 粉史莱姆x5=157, 黑史莱姆x3=135 |
| `已知作者的魔塔/吾乃宅圣 - 六芒星——土灵星` | `small` | 59 | 1 | `1000/5/0/0` | **solved** (PASS) | 1391 (396) | 2.18 | goal=explicit_goal; shops=1/0; 购:+100血x4; 黄一坨x9=364, 青一坨x6=235, 红一坨x9=223, 小一坨x7=194 |
| `已知作者的魔塔/x寒冰史莱姆x - 宇宙最渣之塔` | `small` | 68 | 0 | `1000/8/4/10` | **solved** (PASS) | 9278 (303) | 5.22 | goal=strongest_top_floor; shops=0/0; 银角大王x1=3185, 双剑战士x1=1905, 骷髅队长x4=1648, 红头怪x4=1543 |
| `未知作者的魔塔/拯救大熊` | `small` | 70 | 2 | `1000/5/0/0` | **solved** (PASS) | 121 (121) | 2.37 | goal=explicit_goal; shops=2/0; 购:+1攻x21, +1防x4; 史莱姆王x1=2370, 绿头怪x23=578, 小蝙蝠x13=465, 红头怪x12=412 |
| `已知作者的魔塔/GYL_永恒 - 勇士之心` | `small` | 82 | 0 | `1000/5/0/0` | **solved** (PASS) | 314 (170) | 1.2 | goal=strongest_top_floor; shops=0/0; 紫史莱姆x4=2304, 橙史莱姆x32=817, 小史莱姆x9=556, 黄史莱姆x10=526 |
| `已知作者的魔塔/风魔卡卡西 - 秋季危机` | `small` | 0 | 0 | `-` | **unsupported** | - | 0.0 | Tower contains autonomous moving events |
| `未知作者的魔塔/勇士之心` | `small` | 82 | 0 | `1000/5/0/0` | **duplicate** | - | 0.0 | 同构镜像于 `已知作者的魔塔/GYL_永恒 - 勇士之心` |
| `未知作者的魔塔/夺回我的塔` | `small` | 82 | 2 | `100/1/0/0` | **unsolved** | - | 12.1 | goal=explicit_boss, near_prog=187, near_hp=8, reach_shops=[1], near_stats=42/30/17G/0XP, shops_ignored=1, dw=1 |
| `已知作者的魔塔/herbsmog - 魔塔——恶魔刀锋10层测试版` | `small` | 87 | 2 | `1000/10/10/0` | **invalid_static** | - | 0.0 | health_check:goal_unreachable |
| `已知作者的魔塔/AOC871876384 - 方块大厦` | `small` | 90 | 0 | `1000/14/7/1` | **solved** (PASS) | 7226 (254) | 7.87 | goal=strongest_top_floor; shops=0/0; 骷髅兵x12=1788, 蝙蝠x15=1752, 骷髅兵+x3=1613, 蝙蝠+x2=908 |
| `已知作者的魔塔/入川为王 - 计算大赛` | `small` | 94 | 0 | `800/0/0/0` | **solved** (PASS) | 1588 (516) | 3.46 | goal=explicit_boss; shops=0/0; 金骑士x1=624, 红衣法师x4=516, 蓝法师x3=354, 小蝙蝠x12=306 |
| `已知作者的魔塔/130_709 - 刘氏十层塔` | `small` | 97 | 0 | `1000/10/10/0` | **solved** (PASS) | 555 (39) | 4.91 | goal=strongest_top_floor; shops=0/0; 骷髅人x10=2674, 骷髅王x1=1591, 大史莱姆x12=988, 骷髅士兵x5=918 |
| `未知作者的魔塔/刘氏十层塔（宝霞改）` | `small` | 97 | 0 | `1000/10/10/0` | **solved** (PASS) | 555 (39) | 4.92 | goal=strongest_top_floor; shops=0/0; 骷髅人x10=2674, 骷髅王x1=1591, 大史莱姆x12=988, 骷髅士兵x5=918 |
| `未知作者的魔塔/小亮闯魔塔` | `small` | 97 | 2 | `1000/10/10/0` | **solved** (PASS) | 626 (5) | 5.01 | goal=explicit_goal; shops=2/0; 购:+2防x10, +5攻x9, +1攻x6; 魔王x1=3549, 剑士:128x5=3234, 丧尸士兵x5=2507, 武士:64x4=2400 |
| `未知作者的魔塔/神秘の世界` | `small` | 98 | 0 | `1/0/0/0` | **invalid_static** | - | 0.0 | health_check:boss_unbreakable |
| `已知作者的魔塔/吾乃宅圣 - 蜗牛与塔` | `small` | 100 | 0 | `1000/1/0/0` | **invalid_static** | - | 0.0 | health_check:goal_unreachable |
| `已知作者的魔塔/吾乃宅圣 - 蜗牛与塔2` | `small` | 100 | 0 | `1000/1/0/0` | **duplicate** | - | 0.0 | 同构镜像于 `已知作者的魔塔/吾乃宅圣 - 蜗牛与塔` |
| `已知作者的魔塔/数码宝贝51 - 魔塔水潭` | `small` | 101 | 2 | `1000/12/12/10` | **solved** (PASS) | 8327 (223) | 2.22 | goal=explicit_goal; shops=2/0; 购:+1攻/+2防/+390血x20; 皇家骑士x11=2934, 打人骷髅x20=1998, 肉团巨人x18=1492, 杀人僵尸x20=1156 |
| `已知作者的魔塔/大油肉球 - 一个多小时盖的10层塔` | `small` | 109 | 2 | `1000/10/10/0` | **solved** (PASS) | 2941 (82) | 2.43 | goal=strongest_top_floor; shops=2/2; 购:+3攻x17, +500血x6, +3防x2; 初级法师:64x10=1600, 骷髅士兵x4=1279, 骷髅队长x1=1170, 黑史莱姆x7=1002 |
| `已知作者的魔塔/大油肉球 - 一个多小时盖的10层塔/一个多小时盖的10层塔` | `small` | 109 | 2 | `1000/10/10/0` | **duplicate** | - | 0.0 | 同构镜像于 `已知作者的魔塔/大油肉球 - 一个多小时盖的10层塔` |
| `已知作者的魔塔/axt003 - 元素冒险v0.1` | `small` | 110 | 1 | `10/2/2/0` | **solved** (PASS) | 13 (3) | 2.21 | goal=strongest_top_floor; shops=1/0; 购:+1防x5; 氦x61=17, 锂x10=12, 氢x26=2 |
| `未知作者的魔塔/士兵魔塔` | `small` | 112 | 6 | `1000/10/10/0` | **solved** (PASS) | 120 (65) | 13.82 | goal=explicit_goal; shops=6/0; 购:+1攻x19, +2防x13, +3攻x11, +6攻x9, +800血x6, +7攻x3; 士兵16号x1=6050, 士兵9号x1=3942, 士兵15号x11=3784, 士兵11号x13=2742 |
| `已知作者的魔塔/暗de回廊 - 某塔` | `medium` | 122 | 1 | `1000/10/10/0` | **solved** (PASS) | 2053 (33) | 2.54 | goal=strongest_top_floor; shops=1/0; 购:+2攻x2; 小蝙蝠x29=866, 骷髅士兵x19=848, 初级法师x16=576, 骷髅人x21=556 |
| `未知作者的魔塔/拯救死刑者测试版` | `medium` | 0 | 0 | `-` | **unsupported** | - | 0.0 | Tower contains autonomous moving events |
| `未知作者的魔塔/改打毛！` | `medium` | 125 | 0 | `10000/200/200/0` | **unsolved** | - | 0.94 | goal=strongest_top_floor, near_prog=105, near_hp=10011 |
| `已知作者的魔塔/伋 - 蓝色魔塔` | `medium` | 127 | 1 | `500/200/100/1000` | **invalid_static** | - | 0.0 | health_check:goal_unreachable |
| `未知作者的魔塔/雪莲魔塔` | `medium` | 130 | 2 | `1000/10/10/0` | **solved** (PASS) | 2167 (23) | 2.27 | goal=explicit_boss; shops=2/0; 购:+3攻x28, 钥匙x5, +350血x3, +3防x3; 雪莲魔王x1=3010, 雪莲剑士:128x5=1906, 雪莲骷髅x18=1574, 雪莲骑士:512x3=1372 |
| `已知作者的魔塔/初晴_后雨windy - 黑暗·神秘阁楼` | `medium` | 131 | 1 | `1000/10/10/0` | **solved** (PASS) | 3545 (43) | 9.73 | goal=explicit_boss; shops=1/0; 购:+4防x33, +2攻x31, +1000血x4; 黑暗骑士x8=3961, 魔法警卫x4=2681, 兽面人x8=1703, 灵法师x4=1485 |
| `未知作者的魔塔/魔塔样板7630(1)` | `medium` | 139 | 1 | `1000/10/10/0` | **solved** (PASS) | 10829 (955) | 2.2 | goal=strongest_top_floor; shops=1/0; 初级法师x22=190, 中级法师x6=180, 绿史莱姆x16=151, 红史莱姆x20=116 |
| `未知作者的魔塔/AA魔塔10层正式版` | `medium` | 142 | 6 | `1000/10/10/0` | **solved** (PASS) | 879 (5) | 2.39 | goal=explicit_goal; shops=6/0; 购:+4攻x25, +2防x23, +15攻x13, +1500血x7, +3攻x5, +1攻x4, +6攻x4, +4防x2, +500血x2, +800血x2, 钥匙x2, +125血x1, +400血x1; 魔王x1=4994, 史莱姆人x13=2562, 丧尸士兵x11=2402, 剑士x5=2182 |
| `已知作者的魔塔/挖出兔宝宝 - 拯救小明` | `medium` | 145 | 3 | `1000/10/10/0` | **solved** (PASS) | 6982 (10) | 2.72 | goal=explicit_goal; shops=3/0; 购:+4攻x57, +6攻/+6防/+600血x13, 钥匙x9, +4防x7, +600血x4; 剑士x6=4389, 卫兵x15=2271, 骷髅人x23=2238, 红蝙蝠x16=1945 |
| `已知作者的魔塔/时光无限停止 - 剑域` | `medium` | 148 | 2 | `1000/10/10/0` | **invalid_static** | - | 0.0 | health_check:goal_unreachable |
| `已知作者的魔塔/我爱魔塔吧 - 魔灵神塔第一部` | `medium` | 154 | 1 | `100/9/9/0` | **invalid_static** | - | 0.0 | health_check:goal_unreachable |
| `已知作者的魔塔/结界卫兵 - 魔塔——拯救小亮` | `medium` | 154 | 5 | `1000/10/10/0` | **solved** (PASS) | 371 (25) | 2.65 | goal=explicit_goal; shops=5/0; 购:+4攻x84, +5攻/+5防/+500血x7, +10攻/+10防/+1000血x3, +400血x2, +4防x2, 钥匙x2; 魔王x1=6216, 骷髅队长x1=3740, 高级巫师:64x6=1800, 高级卫兵x12=1550 |
| `已知作者的魔塔/飞舞的小毬 - 听雨之城` | `medium` | 173 | 0 | `100/0/0/0` | **invalid_static** | - | 0.0 | health_check:goal_unreachable |
| `已知作者的魔塔/魔羊羊1 - 兔魔塔/魔羊羊1 - 兔魔塔` | `medium` | 177 | 1 | `100/1/1/0` | **solved** (PASS) | 534 (77) | 2.64 | goal=strongest_top_floor; shops=1/0; 购:+1攻x25, +200血x6, +1防x5; 法师英才:64x12=2167, 魔法督导:64x1=2020, 铁拳兵x7=1428, 初级卫兵x13=799 |
| `已知作者的魔塔/925slm_jl - 拍拍运-10层正式版` | `medium` | 181 | 0 | `1000/100/100/0` | **solved** (PASS) | 8477 (214) | 6.86 | goal=explicit_boss; shops=0/0; 庄佳x1=300000, 魔运x1=63000, 无限运x11=57455, 我赢了x12=57250 |
| `已知作者的魔塔/逆徊十六天 - ETD改塔v1.0（红海）` | `medium` | 187 | 3 | `500/15/10/0` | **solved** (PASS) | 4298 (500) | 13.47 | goal=strongest_top_floor; shops=3/0; 购:钥匙x17; 老人x1=17738, 双手剑士x33=11694, 高级卫兵x33=10751, 复仇者x4=8634 |
| `已知作者的魔塔/红魔圣帝 - 神秘魔塔世界10` | `medium` | 189 | 0 | `500/200/100/1000` | **unsolved** | - | 0.21 | goal=strongest_top_floor, near_prog=0, near_hp=None, ign_lv=9, dw=4 |
| `未知作者的魔塔/000魔塔` | `medium` | 205 | 2 | `1000/10/10/0` | **solved** (PASS) | 2809 (44) | 2.71 | goal=explicit_boss; shops=2/0; 购:+2攻x32, +1攻x4, +300血x3; 蓝衣警卫:64x41=5685, 绿衣警卫:64x19=4870, 麻衣法师:64x12=3084, 黄头怪x35=1581 |
| `已知作者的魔塔/红魔圣帝 - 七彩vs中级` | `medium` | 222 | 1 | `500/200/100/1000` | **solved** (PASS) | 11025 (500) | 2.58 | goal=strongest_top_floor; shops=1/0; 购:+400血x6 |
| `未知作者的魔塔/方方魔塔` | `medium` | 271 | 3 | `1000/10/10/0` | **unsolved** | - | 15.0 | goal=boss_name, near_prog=466, near_hp=2593, reach_shops=[0, 1, 2], near_stats=280/182/25G/0XP, dw=7 |
| `已知作者的魔塔/ichbinsehrdick - 巴别塔` | `medium` | 273 | 1 | `700/10/10/0` | **solved** (PASS) | 4221 (700) | 14.46 | goal=explicit_boss; shops=1/0; 购:+2攻x54, +2防x41, +400血x1; 魔王x1=13837, 魔王近卫x7=6295, 黑暗骑士x7=3662, 骷髅统帅x8=3307 |
| `已知作者的魔塔/sxdan - 用鼠标控制的魔塔` | `large` | 0 | 0 | `-` | **unsupported** | - | 0.0 | Tower contains autonomous moving events |
| `已知作者的魔塔/ji00003924 - 飒吧人大作战` | `large` | 330 | 0 | `1000/10/10/10` | **unsolved** | - | 0.94 | goal=explicit_boss, near_prog=48, near_hp=206, dw=7 |
| `已知作者的魔塔/愛缘 - 魔塔——拯救小红` | `large` | 356 | 5 | `1000/10/10/0` | **unsolved** | - | 15.02 | goal=explicit_goal, near_prog=536, near_hp=212, reach_shops=[0, 1, 2, 3], near_stats=739/227/120G/262XP |
| `已知作者的魔塔/结界卫兵 - 魔塔——寻找10000元` | `large` | 424 | 6 | `1000/10/10/0` | **solved** (PASS) | 35511 (15) | 14.18 | goal=explicit_goal; shops=6/0; 购:+4攻x391, 钥匙x15, +3攻x10, +10攻/+10防/+1000血x9, +500血x9, +6防x6, +3防x3, +6攻x1, +800血x1; 剑士:128x13=4330, 蓝骑士x15=1732, 红蝙蝠:128x11=1686, 黄魔王x1=1645 |
| `已知作者的魔塔/Wangdi96513 - 连击大冒险/Wangdi96513 - 连击大冒险1（删掉作弊宝石）` | `large` | 455 | 4 | `300/5/0/0` | **invalid_static** | - | 0.0 | health_check:goal_unreachable |
| `已知作者的魔塔/Wangdi96513 - 连击大冒险/Wangdi96513 - 连击大冒险1` | `large` | 455 | 4 | `100/2/0/0` | **invalid_static** | - | 0.0 | health_check:goal_unreachable |
| `已知作者的魔塔/Wangdi96513 - 连击大冒险/Wangdi96513 - 连击大冒险1（疑似被修改）` | `large` | 455 | 4 | `100/2/0/0` | **duplicate** | - | 0.0 | 同构镜像于 `已知作者的魔塔/Wangdi96513 - 连击大冒险/Wangdi96513 - 连击大冒险1` |
| `未知作者的魔塔/魔塔十一` | `large` | 466 | 1 | `500/200/100/1000` | **unsolved** | - | 1.06 | goal=boss_name, near_prog=2, near_hp=500, reach_shops=[], near_stats=200/103/8G/1XP, dw=67 |
