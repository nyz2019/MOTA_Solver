# RMXP S1 全量静态塔批量实测与阻塞归因报告

## 一、 总览

- 每塔搜索预算：`seconds=15`、`width=300`，全量通过路线均经 `verify_records(..., require_economy=True)` 校验。
- S1 候选条目：**62**（去重后独立作品：**58**，同构重复：4）
- 不支持 / 解析失败：**3** `unsupported` + **0** `parse_error`
- 成功转入 `StaticTowerIR` 独立塔：**55**（有效静态塔 **45**，`invalid_static` **10**）
- **完整通关且独立回放验算通过／有效静态塔：`38 / 45`**（占比 **84.4%**）
- EXP 店／收费门／开放纯装饰暗墙累计解析：**13/0/184**

## 二、 按规模分层汇总

| 规模 | 候选数 | 独立塔 | `unsupported` | `invalid_static` | 有效静态塔 | 通关且验算 PASS | 有效通过率 |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `micro` | 9 | 9 | 0 | 1 | 8 | **8** | 100.0% |
| `small` | 24 | 21 | 1 | 3 | 17 | **15** | 88.2% |
| `medium` | 21 | 21 | 1 | 4 | 16 | **14** | 87.5% |
| `large` | 8 | 7 | 1 | 2 | 4 | **1** | 25.0% |

## 三、 未解与阻塞原因聚类

- 状态分布：`{'solved': 38, 'invalid_static': 10, 'unsolved': 7, 'unsupported': 3}`
- `invalid_static` 分布：`{'health_check:boss_unbreakable': 2, 'health_check:goal_unreachable': 8}`
- `unsupported` 分布：`{'Tower contains autonomous moving events': 3}`
- `unsolved` 主因聚类：`{'shops_ignored': 2, 'search_or_budget': 2, 'ignored_level_items': 1, 'unparsed_dark_walls': 2}`

## 四、 逐塔明细

| 相对路径 | 规模 | 地图怪 | 商店 | 初始(HP/攻/防/魔) | 状态 | 出塔HP (最低) | 耗时(s) | 说明 / 阻塞摘要 |
| :--- | :--- | ---: | ---: | :--- | :---: | :---: | ---: | :--- |
| `已知作者的魔塔/潜海的喀秋莎 - 单层魔塔四合一/这是魔塔` | `micro` | 12 | 0 | `1000/10/10/0` | **solved** (PASS) | 620 (620) | 0.0 | goal=explicit_boss; shops=0/0; 老怪x1=7110, 小兵x2=270 |
| `已知作者的魔塔/潜海的喀秋莎 - 单层魔塔四合一/这更是魔塔` | `micro` | 11 | 0 | `1000/10/10/0` | **solved** (PASS) | 1 (1) | 0.0 | goal=explicit_boss; shops=0/0; 老怪x1=999 |
| `已知作者的魔塔/谁是维生素 - 东方红魔塔完成版` | `micro` | 14 | 0 | `1000/10/10/1` | **invalid_static** | - | 0.0 | health_check:boss_unbreakable |
| `已知作者的魔塔/潜海的喀秋莎 - 单层魔塔四合一/这也是魔塔` | `micro` | 22 | 0 | `1000/10/10/0` | **solved** (PASS) | 510 (510) | 0.01 | goal=explicit_boss; shops=0/0; 老怪x1=9840, 魔人:64x2=2184, 死人:16x1=960, 十字:8x2=950 |
| `已知作者的魔塔/魔ァ魂 - 侦途/魔ァ魂 - 侦途第5集` | `micro` | 22 | 1 | `1000/10/10/10` | **solved** (PASS) | 274 (274) | 0.98 | goal=strongest_top_floor; shops=1/0; 购:+1攻x12; 灵魂武士x1=1403, 中咒剑兵:128x2=962, 双手剑兵x2=570, 机甲卫士x1=485 |
| `已知作者的魔塔/冷笑灬红颜 - 休闲单层` | `micro` | 25 | 0 | `1000/10/10/0` | **solved** (PASS) | 118 (118) | 0.27 | goal=boss_name; shops=0/0; BOSS球x1=430, 黑魔球x2=430, 小法师x3=304, 小守卫x1=287 |
| `已知作者的魔塔/Joey·Cooper - 小破孩历险记I` | `micro` | 26 | 1 | `500/5/0/0` | **solved** (PASS) | 2447 (158) | 0.44 | goal=strongest_top_floor; shops=1/0; 购:+100血x9, 钥匙x1; 黑色粘液x8=1200, 紅色粘液x5=694, 青色粘液x3=396, 绿色粘液x7=318 |
| `未知作者的魔塔/魔界迷踪1.1` | `micro` | 27 | 1 | `10000/3000/1000/100` | **solved** (PASS) | 13400 (10000) | 0.08 | goal=strongest_top_floor; shops=1/0; 购:+400血x2 |
| `未知作者的魔塔/不知名的魔塔` | `micro` | 38 | 0 | `10000/200/200/0` | **solved** (PASS) | 43176 (10000) | 0.11 | goal=strongest_top_floor; shops=0/0; 蓝天守卫:128x6=68996, 树木守卫:128x5=35312, 考验者小白:16x1=27180, 大地守卫:64x4=24630 |
| `已知作者的魔塔/manana520 - 七层超级简单塔` | `small` | 47 | 0 | `175/0/0/0` | **solved** (PASS) | 797 (44) | 1.98 | goal=explicit_goal; shops=0/0; 史莱姆王x1=675, 初级法师x11=490, 卫兵x3=229, 骷髅x1=225 |
| `未知作者的魔塔/160之塔（宝霞改）` | `small` | 53 | 0 | `160/1/0/0` | **unsolved** | - | 0.09 | goal=strongest_top_floor, near_prog=41, near_hp=173, shops_ignored=2, dw=2 |
| `已知作者的魔塔/反逆衔尾蛇 - 接龙之塔 第一棒` | `small` | 58 | 0 | `100/2/0/0` | **solved** (PASS) | 167 (9) | 1.41 | goal=strongest_top_floor; shops=0/0; 史莱姆王x1=547, 青史莱姆x9=193, 粉史莱姆x5=157, 黑史莱姆x3=135 |
| `已知作者的魔塔/吾乃宅圣 - 六芒星——土灵星` | `small` | 59 | 1 | `1000/5/0/0` | **solved** (PASS) | 1391 (396) | 2.29 | goal=explicit_goal; shops=1/0; 购:+100血x4; 黄一坨x9=364, 青一坨x6=235, 红一坨x9=223, 小一坨x7=194 |
| `已知作者的魔塔/x寒冰史莱姆x - 宇宙最渣之塔` | `small` | 68 | 0 | `1000/8/4/10` | **solved** (PASS) | 9278 (303) | 5.91 | goal=strongest_top_floor; shops=0/0; 银角大王x1=3185, 双剑战士x1=1905, 骷髅队长x4=1648, 红头怪x4=1543 |
| `未知作者的魔塔/拯救大熊` | `small` | 70 | 2 | `1000/5/0/0` | **solved** (PASS) | 121 (121) | 2.42 | goal=explicit_goal; shops=2/0; 购:+1攻x21, +1防x4; 史莱姆王x1=2370, 绿头怪x23=578, 小蝙蝠x13=465, 红头怪x12=412 |
| `已知作者的魔塔/GYL_永恒 - 勇士之心` | `small` | 82 | 0 | `1000/5/0/0` | **solved** (PASS) | 314 (170) | 1.34 | goal=strongest_top_floor; shops=0/0; 紫史莱姆x4=2304, 橙史莱姆x32=817, 小史莱姆x9=556, 黄史莱姆x10=526 |
| `已知作者的魔塔/风魔卡卡西 - 秋季危机` | `small` | 0 | 0 | `-` | **unsupported** | - | 0.0 | Tower contains autonomous moving events |
| `未知作者的魔塔/勇士之心` | `small` | 82 | 0 | `1000/5/0/0` | **duplicate** | - | 0.0 | 同构镜像于 `已知作者的魔塔/GYL_永恒 - 勇士之心` |
| `未知作者的魔塔/夺回我的塔` | `small` | 82 | 2 | `100/1/0/0` | **unsolved** | - | 13.97 | goal=explicit_boss, near_prog=187, near_hp=8, reach_shops=[1], near_stats=42/30/17G/0XP, shops_ignored=1, dw=1 |
| `已知作者的魔塔/herbsmog - 魔塔——恶魔刀锋10层测试版` | `small` | 87 | 2 | `1000/10/10/0` | **invalid_static** | - | 0.0 | health_check:goal_unreachable |
| `已知作者的魔塔/AOC871876384 - 方块大厦` | `small` | 90 | 0 | `1000/14/7/1` | **solved** (PASS) | 7226 (254) | 8.5 | goal=strongest_top_floor; shops=0/0; 骷髅兵x12=1788, 蝙蝠x15=1752, 骷髅兵+x3=1613, 蝙蝠+x2=908 |
| `已知作者的魔塔/入川为王 - 计算大赛` | `small` | 94 | 0 | `800/0/0/0` | **solved** (PASS) | 1528 (528) | 3.95 | goal=explicit_boss; shops=0/0; 金骑士x1=624, 红衣法师x4=516, 大蝙蝠:128x3=352, 小蝙蝠x12=336 |
| `已知作者的魔塔/130_709 - 刘氏十层塔` | `small` | 97 | 0 | `1000/10/10/0` | **solved** (PASS) | 555 (39) | 5.35 | goal=strongest_top_floor; shops=0/0; 骷髅人x10=2674, 骷髅王x1=1591, 大史莱姆x12=988, 骷髅士兵x5=918 |
| `未知作者的魔塔/刘氏十层塔（宝霞改）` | `small` | 97 | 0 | `1000/10/10/0` | **solved** (PASS) | 555 (39) | 5.3 | goal=strongest_top_floor; shops=0/0; 骷髅人x10=2674, 骷髅王x1=1591, 大史莱姆x12=988, 骷髅士兵x5=918 |
| `未知作者的魔塔/小亮闯魔塔` | `small` | 97 | 2 | `1000/10/10/0` | **solved** (PASS) | 626 (5) | 5.32 | goal=explicit_goal; shops=2/0; 购:+2防x10, +5攻x9, +1攻x6; 魔王x1=3549, 剑士:128x5=3234, 丧尸士兵x5=2507, 武士:64x4=2400 |
| `未知作者的魔塔/神秘の世界` | `small` | 98 | 0 | `1/0/0/0` | **invalid_static** | - | 0.0 | health_check:boss_unbreakable |
| `已知作者的魔塔/吾乃宅圣 - 蜗牛与塔` | `small` | 100 | 0 | `1000/1/0/0` | **invalid_static** | - | 0.0 | health_check:goal_unreachable |
| `已知作者的魔塔/吾乃宅圣 - 蜗牛与塔2` | `small` | 100 | 0 | `1000/1/0/0` | **duplicate** | - | 0.0 | 同构镜像于 `已知作者的魔塔/吾乃宅圣 - 蜗牛与塔` |
| `已知作者的魔塔/数码宝贝51 - 魔塔水潭` | `small` | 101 | 2 | `1000/12/12/10` | **solved** (PASS) | 8179 (223) | 2.21 | goal=explicit_goal; shops=2/0; 购:+1攻/+2防/+390血x20; 皇家骑士x11=2951, 打人骷髅x20=1998, 肉团巨人x18=1481, 杀人僵尸x20=1228 |
| `已知作者的魔塔/大油肉球 - 一个多小时盖的10层塔` | `small` | 109 | 2 | `1000/10/10/0` | **solved** (PASS) | 2941 (82) | 2.48 | goal=strongest_top_floor; shops=2/2; 购:+3攻x17, +500血x6, +3防x2; 初级法师:64x10=1600, 骷髅士兵x4=1279, 骷髅队长x1=1170, 黑史莱姆x7=1002 |
| `已知作者的魔塔/大油肉球 - 一个多小时盖的10层塔/一个多小时盖的10层塔` | `small` | 109 | 2 | `1000/10/10/0` | **duplicate** | - | 0.0 | 同构镜像于 `已知作者的魔塔/大油肉球 - 一个多小时盖的10层塔` |
| `已知作者的魔塔/axt003 - 元素冒险v0.1` | `small` | 110 | 1 | `10/2/2/0` | **solved** (PASS) | 13 (3) | 2.28 | goal=strongest_top_floor; shops=1/0; 购:+1防x5; 氦x61=17, 锂x10=12, 氢x26=2 |
| `未知作者的魔塔/士兵魔塔` | `small` | 112 | 6 | `1000/10/10/0` | **solved** (PASS) | 120 (65) | 13.89 | goal=explicit_goal; shops=6/0; 购:+1攻x19, +2防x13, +3攻x11, +6攻x9, +800血x6, +7攻x3; 士兵16号x1=6050, 士兵9号x1=3942, 士兵15号x11=3784, 士兵11号x13=2742 |
| `已知作者的魔塔/暗de回廊 - 某塔` | `medium` | 122 | 1 | `1000/10/10/0` | **solved** (PASS) | 2079 (72) | 2.6 | goal=strongest_top_floor; shops=1/0; 购:+2攻x1, +400血x1, +4防x1; 骷髅士兵x21=1218, 小蝙蝠x28=964, 初级法师x16=696, 初级卫兵x6=638 |
| `未知作者的魔塔/拯救死刑者测试版` | `medium` | 0 | 0 | `-` | **unsupported** | - | 0.0 | Tower contains autonomous moving events |
| `未知作者的魔塔/改打毛！` | `medium` | 125 | 0 | `10000/200/200/0` | **unsolved** | - | 1.02 | goal=strongest_top_floor, near_prog=105, near_hp=10011 |
| `已知作者的魔塔/伋 - 蓝色魔塔` | `medium` | 127 | 1 | `500/200/100/1000` | **invalid_static** | - | 0.0 | health_check:goal_unreachable |
| `未知作者的魔塔/雪莲魔塔` | `medium` | 130 | 2 | `1000/10/10/0` | **solved** (PASS) | 1601 (23) | 2.29 | goal=explicit_boss; shops=2/0; 购:+3攻x24, +3防x7, 钥匙x4, +350血x3; 雪莲魔王x1=3468, 雪莲剑士:128x5=2116, 雪莲骷髅x18=1543, 雪莲骑士:512x3=1421 |
| `已知作者的魔塔/初晴_后雨windy - 黑暗·神秘阁楼` | `medium` | 131 | 1 | `1000/10/10/0` | **solved** (PASS) | 3545 (43) | 10.18 | goal=explicit_boss; shops=1/0; 购:+4防x33, +2攻x31, +1000血x4; 黑暗骑士x8=3961, 魔法警卫x4=2681, 兽面人x8=1703, 灵法师x4=1485 |
| `未知作者的魔塔/魔塔样板7630(1)` | `medium` | 139 | 1 | `1000/10/10/0` | **solved** (PASS) | 10829 (955) | 2.23 | goal=strongest_top_floor; shops=1/0; 初级法师x22=190, 中级法师x6=180, 绿史莱姆x16=151, 红史莱姆x20=116 |
| `未知作者的魔塔/AA魔塔10层正式版` | `medium` | 142 | 6 | `1000/10/10/0` | **solved** (PASS) | 879 (5) | 2.44 | goal=explicit_goal; shops=6/0; 购:+4攻x25, +2防x23, +15攻x13, +1500血x7, +3攻x5, +1攻x4, +6攻x4, +4防x2, +500血x2, +800血x2, 钥匙x2, +125血x1, +400血x1; 魔王x1=4994, 史莱姆人x13=2562, 丧尸士兵x11=2402, 剑士x5=2182 |
| `已知作者的魔塔/挖出兔宝宝 - 拯救小明` | `medium` | 145 | 3 | `1000/10/10/0` | **solved** (PASS) | 6700 (10) | 2.8 | goal=explicit_goal; shops=3/0; 购:+4攻x57, +6攻/+6防/+600血x13, 钥匙x9, +4防x7, +600血x4; 剑士x6=5468, 骷髅人x23=2238, 卫兵x15=2057, 红蝙蝠x16=1950 |
| `已知作者的魔塔/时光无限停止 - 剑域` | `medium` | 148 | 2 | `1000/10/10/0` | **invalid_static** | - | 0.0 | health_check:goal_unreachable |
| `已知作者的魔塔/我爱魔塔吧 - 魔灵神塔第一部` | `medium` | 154 | 1 | `100/9/9/0` | **invalid_static** | - | 0.0 | health_check:goal_unreachable |
| `已知作者的魔塔/结界卫兵 - 魔塔——拯救小亮` | `medium` | 154 | 5 | `1000/10/10/0` | **solved** (PASS) | 1697 (7) | 2.75 | goal=explicit_goal; shops=5/0; 购:+4攻x40, +10攻x21, +5攻/+5防/+500血x7, +10攻/+10防/+1000血x3, +400血x2, 钥匙x1; 魔王x1=4972, 骷髅队长x1=3740, 士兵x9=1844, 高级巫师:64x6=1800 |
| `已知作者的魔塔/飞舞的小毬 - 听雨之城` | `medium` | 173 | 0 | `100/0/0/0` | **invalid_static** | - | 0.0 | health_check:goal_unreachable |
| `已知作者的魔塔/魔羊羊1 - 兔魔塔/魔羊羊1 - 兔魔塔` | `medium` | 177 | 1 | `100/1/1/0` | **solved** (PASS) | 534 (77) | 2.71 | goal=strongest_top_floor; shops=1/0; 购:+1攻x25, +200血x6, +1防x5; 法师英才:64x12=2167, 魔法督导:64x1=2020, 铁拳兵x7=1428, 初级卫兵x13=799 |
| `已知作者的魔塔/925slm_jl - 拍拍运-10层正式版` | `medium` | 181 | 0 | `1000/100/100/0` | **solved** (PASS) | 8477 (214) | 7.34 | goal=explicit_boss; shops=0/0; 庄佳x1=300000, 魔运x1=63000, 无限运x11=57455, 我赢了x12=57250 |
| `已知作者的魔塔/逆徊十六天 - ETD改塔v1.0（红海）` | `medium` | 187 | 3 | `500/15/10/0` | **solved** (PASS) | 2071 (500) | 11.7 | goal=strongest_top_floor; shops=3/0; 购:钥匙x19; 老人x1=17738, 高级卫兵x33=13710, 双手剑士x33=11187, 骷髅王x5=10026 |
| `已知作者的魔塔/红魔圣帝 - 神秘魔塔世界10` | `medium` | 189 | 0 | `500/200/100/1000` | **unsolved** | - | 0.25 | goal=strongest_top_floor, near_prog=0, near_hp=None, ign_lv=9, dw=4 |
| `未知作者的魔塔/000魔塔` | `medium` | 205 | 2 | `1000/10/10/0` | **solved** (PASS) | 2809 (44) | 2.64 | goal=explicit_boss; shops=2/0; 购:+2攻x32, +1攻x4, +300血x3; 蓝衣警卫:64x41=5685, 绿衣警卫:64x19=4870, 麻衣法师:64x12=3084, 黄头怪x35=1581 |
| `已知作者的魔塔/红魔圣帝 - 七彩vs中级` | `medium` | 222 | 1 | `500/200/100/1000` | **solved** (PASS) | 11025 (500) | 2.6 | goal=strongest_top_floor; shops=1/0; 购:+400血x6 |
| `未知作者的魔塔/方方魔塔` | `medium` | 271 | 3 | `1000/10/10/0` | **solved** (PASS) | 116 (96) | 13.66 | goal=boss_name; shops=3/0; 购:+3攻x22, +7攻x9, +3防x6, 钥匙x6, +700血x2, +300血x1, +7防x1; 兽人武士:16x16=6112, 冥灵魔王x1=3900, 史莱姆王x14=3756, 大史莱姆x19=3212 |
| `已知作者的魔塔/ichbinsehrdick - 巴别塔` | `medium` | 273 | 1 | `700/10/10/0` | **solved** (PASS) | 6483 (700) | 14.34 | goal=explicit_boss; shops=1/0; 购:+2攻x52, +2防x44; 魔王x1=14338, 魔王近卫x7=5862, 黑暗骑士x7=3755, 红骑士x8=3492 |
| `已知作者的魔塔/sxdan - 用鼠标控制的魔塔` | `large` | 0 | 0 | `-` | **unsupported** | - | 0.0 | Tower contains autonomous moving events |
| `已知作者的魔塔/ji00003924 - 飒吧人大作战` | `large` | 330 | 0 | `1000/10/10/10` | **unsolved** | - | 0.99 | goal=explicit_boss, near_prog=48, near_hp=206, dw=7 |
| `已知作者的魔塔/愛缘 - 魔塔——拯救小红` | `large` | 356 | 5 | `1000/10/10/0` | **unsolved** | - | 15.01 | goal=explicit_goal, near_prog=500, near_hp=518, reach_shops=[0, 1, 2, 3], near_stats=675/222/125G/68XP |
| `已知作者的魔塔/结界卫兵 - 魔塔——寻找10000元` | `large` | 424 | 6 | `1000/10/10/0` | **solved** (PASS) | 37349 (9) | 6.96 | goal=explicit_goal; shops=6/0; 购:+4攻x388, +3攻x14, 钥匙x13, +10攻/+10防/+1000血x9, +500血x9, +6攻x8; 剑士:128x13=3662, 丧尸士兵x16=1702, 蓝骑士x15=1692, 大蝙蝠:128x17=1642 |
| `已知作者的魔塔/Wangdi96513 - 连击大冒险/Wangdi96513 - 连击大冒险1（删掉作弊宝石）` | `large` | 455 | 4 | `300/5/0/0` | **invalid_static** | - | 0.0 | health_check:goal_unreachable |
| `已知作者的魔塔/Wangdi96513 - 连击大冒险/Wangdi96513 - 连击大冒险1` | `large` | 455 | 4 | `100/2/0/0` | **invalid_static** | - | 0.0 | health_check:goal_unreachable |
| `已知作者的魔塔/Wangdi96513 - 连击大冒险/Wangdi96513 - 连击大冒险1（疑似被修改）` | `large` | 455 | 4 | `100/2/0/0` | **duplicate** | - | 0.0 | 同构镜像于 `已知作者的魔塔/Wangdi96513 - 连击大冒险/Wangdi96513 - 连击大冒险1` |
| `未知作者的魔塔/魔塔十一` | `large` | 466 | 1 | `500/200/100/1000` | **unsolved** | - | 1.11 | goal=boss_name, near_prog=2, near_hp=500, reach_shops=[], near_stats=200/103/8G/1XP, dw=67 |
