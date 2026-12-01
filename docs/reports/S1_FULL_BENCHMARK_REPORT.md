# RMXP S1 全量静态塔批量实测与阻塞归因报告

## 一、 总览

- 每塔搜索预算：`seconds=15`、`width=300`，全量通过路线均经 `verify_records(..., require_economy=True)` 校验。
- S1 候选条目：**64**（去重后独立作品：**60**，同构重复：4）
- 不支持 / 解析失败：**3** `unsupported` + **0** `parse_error`
- 成功转入 `StaticTowerIR` 独立塔：**57**（有效静态塔 **47**，`invalid_static` **10**）
- **完整通关且独立回放验算通过／有效静态塔：`32 / 47`**（占比 **68.1%**）
- EXP 店／收费门／开放纯装饰暗墙累计解析：**12/0/185**

## 二、 按规模分层汇总

| 规模 | 候选数 | 独立塔 | `unsupported` | `invalid_static` | 有效静态塔 | 通关且验算 PASS | 有效通过率 |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `micro` | 9 | 9 | 0 | 1 | 8 | **8** | 100.0% |
| `small` | 25 | 22 | 1 | 3 | 18 | **13** | 72.2% |
| `medium` | 22 | 22 | 1 | 4 | 17 | **11** | 64.7% |
| `large` | 8 | 7 | 1 | 2 | 4 | **0** | 0.0% |

## 三、 未解与阻塞原因聚类

- 状态分布：`{'solved': 32, 'invalid_static': 10, 'unsolved': 15, 'unsupported': 3}`
- `invalid_static` 分布：`{'health_check:boss_unbreakable': 2, 'health_check:goal_unreachable': 8}`
- `unsupported` 分布：`{'Tower contains autonomous moving events': 3}`
- `unsolved` 主因聚类：`{'shops_ignored': 2, 'ignored_equip_items': 1, 'search_or_budget': 5, 'unparsed_dark_walls': 6, 'ignored_level_items': 1}`

## 四、 逐塔明细

| 相对路径 | 规模 | 地图怪 | 商店 | 初始(HP/攻/防/魔) | 状态 | 出塔HP (最低) | 耗时(s) | 说明 / 阻塞摘要 |
| :--- | :--- | ---: | ---: | :--- | :---: | :---: | ---: | :--- |
| `已知作者的魔塔/潜海的喀秋莎 - 单层魔塔四合一/这是魔塔` | `micro` | 12 | 0 | `1000/10/10/0` | **solved** (PASS) | 620 (620) | 0.0 | goal=explicit_boss; shops=0/0; 老怪x1=7110, 小兵x2=270 |
| `已知作者的魔塔/潜海的喀秋莎 - 单层魔塔四合一/这更是魔塔` | `micro` | 11 | 0 | `1000/10/10/0` | **solved** (PASS) | 1 (1) | 0.0 | goal=explicit_boss; shops=0/0; 老怪x1=999 |
| `已知作者的魔塔/谁是维生素 - 东方红魔塔完成版` | `micro` | 14 | 0 | `1000/10/10/1` | **invalid_static** | - | 0.0 | health_check:boss_unbreakable |
| `已知作者的魔塔/潜海的喀秋莎 - 单层魔塔四合一/这也是魔塔` | `micro` | 22 | 0 | `1000/10/10/0` | **solved** (PASS) | 510 (510) | 0.01 | goal=explicit_boss; shops=0/0; 老怪x1=9840, 魔人:64x2=2184, 死人:16x1=960, 十字:8x2=950 |
| `已知作者的魔塔/魔ァ魂 - 侦途/魔ァ魂 - 侦途第5集` | `micro` | 22 | 1 | `1000/10/10/10` | **solved** (PASS) | 256 (256) | 3.15 | goal=strongest_top_floor; shops=1/0; 购:+1攻x12; 灵魂武士x1=1403, 中咒剑兵:128x2=962, 双手剑兵x2=570, 机甲卫士x1=485 |
| `已知作者的魔塔/冷笑灬红颜 - 休闲单层` | `micro` | 25 | 0 | `1000/10/10/0` | **solved** (PASS) | 118 (118) | 4.77 | goal=boss_name; shops=0/0; BOSS球x1=430, 黑魔球x2=430, 小法师x3=309, 小守卫x1=287 |
| `已知作者的魔塔/Joey·Cooper - 小破孩历险记I` | `micro` | 26 | 1 | `500/5/0/0` | **solved** (PASS) | 2447 (158) | 1.49 | goal=strongest_top_floor; shops=1/0; 购:+100血x9, 钥匙x1; 黑色粘液x8=1200, 紅色粘液x5=694, 青色粘液x3=396, 绿色粘液x7=318 |
| `未知作者的魔塔/魔界迷踪1.1` | `micro` | 27 | 1 | `10000/3000/1000/100` | **solved** (PASS) | 13400 (10000) | 0.09 | goal=strongest_top_floor; shops=1/0; 购:+400血x2 |
| `未知作者的魔塔/不知名的魔塔` | `micro` | 38 | 0 | `10000/200/200/0` | **solved** (PASS) | 43176 (10000) | 5.99 | goal=strongest_top_floor; shops=0/0; 蓝天守卫:128x6=68996, 树木守卫:128x5=35312, 考验者小白:16x1=27180, 大地守卫:64x4=24630 |
| `已知作者的魔塔/manana520 - 七层超级简单塔` | `small` | 47 | 0 | `175/0/0/0` | **solved** (PASS) | 493 (44) | 15.0 | goal=explicit_goal; shops=0/0; 史莱姆王x1=855, 初级法师x11=590, 骷髅x1=325, 小莱姆x5=171 |
| `未知作者的魔塔/160之塔（宝霞改）` | `small` | 53 | 0 | `160/1/0/0` | **unsolved** | - | 1.04 | goal=strongest_top_floor, near_prog=41, near_hp=173, shops_ignored=2, dw=2 |
| `已知作者的魔塔/反逆衔尾蛇 - 接龙之塔 第一棒` | `small` | 58 | 0 | `100/2/0/0` | **solved** (PASS) | 161 (9) | 15.0 | goal=strongest_top_floor; shops=0/0; 史莱姆王x1=547, 青史莱姆x9=200, 粉史莱姆x5=177, 黑史莱姆x3=135 |
| `已知作者的魔塔/吾乃宅圣 - 六芒星——土灵星` | `small` | 59 | 1 | `1000/5/0/0` | **solved** (PASS) | 1159 (352) | 10.06 | goal=explicit_goal; shops=1/0; 购:+100血x4; 黄一坨x9=422, 青一坨x6=355, 红一坨x9=231, 小一坨x7=201 |
| `已知作者的魔塔/x寒冰史莱姆x - 宇宙最渣之塔` | `small` | 68 | 0 | `1000/8/4/10` | **solved** (PASS) | 9093 (303) | 15.0 | goal=strongest_top_floor; shops=0/0; 银角大王x1=3185, 双剑战士x1=1905, 骷髅队长x4=1648, 红头怪x4=1543 |
| `未知作者的魔塔/拯救大熊` | `small` | 70 | 2 | `1000/5/0/0` | **solved** (PASS) | 71 (71) | 15.03 | goal=explicit_goal; shops=2/0; 购:+1攻x21, +1防x4; 史莱姆王x1=2370, 绿头怪x22=600, 小蝙蝠x13=459, 红头怪x12=458 |
| `已知作者的魔塔/GYL_永恒 - 勇士之心` | `small` | 82 | 0 | `1000/5/0/0` | **solved** (PASS) | 314 (170) | 15.0 | goal=strongest_top_floor; shops=0/0; 紫史莱姆x4=2304, 橙史莱姆x32=817, 小史莱姆x9=556, 黄史莱姆x10=526 |
| `已知作者的魔塔/风魔卡卡西 - 秋季危机` | `small` | 0 | 0 | `-` | **unsupported** | - | 0.0 | Tower contains autonomous moving events |
| `未知作者的魔塔/勇士之心` | `small` | 82 | 0 | `1000/5/0/0` | **duplicate** | - | 0.0 | 同构镜像于 `已知作者的魔塔/GYL_永恒 - 勇士之心` |
| `未知作者的魔塔/夺回我的塔` | `small` | 82 | 2 | `100/1/0/0` | **unsolved** | - | 9.09 | goal=explicit_boss, near_prog=178, near_hp=9, reach_shops=[1], near_stats=41/28/38G/0XP, shops_ignored=1, dw=1 |
| `已知作者的魔塔/641_6700417 - 生命之林` | `small` | 86 | 0 | `100/1/0/0` | **unsolved** | - | 0.54 | goal=explicit_goal, near_prog=46, near_hp=7 |
| `已知作者的魔塔/herbsmog - 魔塔——恶魔刀锋10层测试版` | `small` | 87 | 2 | `1000/10/10/0` | **invalid_static** | - | 0.0 | health_check:goal_unreachable |
| `已知作者的魔塔/AOC871876384 - 方块大厦` | `small` | 90 | 0 | `1000/14/7/1` | **solved** (PASS) | 7074 (254) | 15.0 | goal=strongest_top_floor; shops=0/0; 骷髅兵x11=1953, 蝙蝠x12=1356, 骷髅兵+x2=1238, 史莱姆+x1=1039 |
| `已知作者的魔塔/入川为王 - 计算大赛` | `small` | 94 | 0 | `800/0/0/0` | **solved** (PASS) | 1196 (252) | 15.01 | goal=explicit_boss; shops=0/0; 金骑士x1=767, 大蝙蝠:128x3=574, 红衣法师x3=519, 蓝法师x4=412 |
| `已知作者的魔塔/130_709 - 刘氏十层塔` | `small` | 97 | 0 | `1000/10/10/0` | **solved** (PASS) | 407 (75) | 15.0 | goal=strongest_top_floor; shops=0/0; 骷髅人x8=2632, 骷髅王x1=1710, 大史莱姆x12=1004, 初级法师x9=860 |
| `未知作者的魔塔/刘氏十层塔（宝霞改）` | `small` | 97 | 0 | `1000/10/10/0` | **solved** (PASS) | 407 (75) | 15.0 | goal=strongest_top_floor; shops=0/0; 骷髅人x8=2632, 骷髅王x1=1710, 大史莱姆x12=1004, 初级法师x9=860 |
| `未知作者的魔塔/小亮闯魔塔` | `small` | 97 | 2 | `1000/10/10/0` | **unsolved** | - | 7.52 | goal=explicit_goal, near_prog=121, near_hp=470, reach_shops=[0, 1], near_stats=79/41/27G/0XP |
| `未知作者的魔塔/神秘の世界` | `small` | 98 | 0 | `1/0/0/0` | **invalid_static** | - | 0.0 | health_check:boss_unbreakable |
| `已知作者的魔塔/吾乃宅圣 - 蜗牛与塔` | `small` | 100 | 0 | `1000/1/0/0` | **invalid_static** | - | 0.0 | health_check:goal_unreachable |
| `已知作者的魔塔/吾乃宅圣 - 蜗牛与塔2` | `small` | 100 | 0 | `1000/1/0/0` | **duplicate** | - | 0.0 | 同构镜像于 `已知作者的魔塔/吾乃宅圣 - 蜗牛与塔` |
| `已知作者的魔塔/数码宝贝51 - 魔塔水潭` | `small` | 101 | 2 | `1000/12/12/10` | **solved** (PASS) | 7723 (39) | 12.11 | goal=explicit_goal; shops=2/0; 购:+1攻/+2防/+390血x20; 皇家骑士x11=3061, 打人骷髅x20=1892, 肉团巨人x18=1422, 杀人僵尸x20=1265 |
| `已知作者的魔塔/大油肉球 - 一个多小时盖的10层塔` | `small` | 109 | 2 | `1000/10/10/0` | **solved** (PASS) | 2592 (10) | 4.86 | goal=strongest_top_floor; shops=2/0; 购:+3攻x19, +500血x6; 初级法师:64x10=1650, 骷髅士兵x4=1370, 骷髅队长x1=1170, 黑史莱姆x7=1022 |
| `已知作者的魔塔/大油肉球 - 一个多小时盖的10层塔/一个多小时盖的10层塔` | `small` | 109 | 2 | `1000/10/10/0` | **duplicate** | - | 0.0 | 同构镜像于 `已知作者的魔塔/大油肉球 - 一个多小时盖的10层塔` |
| `已知作者的魔塔/axt003 - 元素冒险v0.1` | `small` | 110 | 1 | `10/2/2/0` | **solved** (PASS) | 15 (5) | 15.02 | goal=strongest_top_floor; shops=1/0; 购:+1防x5, +1攻x1; 氦x62=15, 锂x11=12, 氢x23=2 |
| `未知作者的魔塔/士兵魔塔` | `small` | 112 | 6 | `1000/10/10/0` | **unsolved** | - | 13.83 | goal=explicit_goal, near_prog=211, near_hp=3344, reach_shops=[5], near_stats=209/138/295G/63XP, dw=1 |
| `已知作者的魔塔/暗de回廊 - 某塔` | `medium` | 122 | 1 | `1000/10/10/0` | **solved** (PASS) | 1788 (111) | 6.38 | goal=strongest_top_floor; shops=1/0; 购:+2攻x2; 骷髅士兵x19=1002, 小蝙蝠x29=854, 骷髅人x21=796, 初级法师x16=492 |
| `未知作者的魔塔/拯救死刑者测试版` | `medium` | 0 | 0 | `-` | **unsupported** | - | 0.0 | Tower contains autonomous moving events |
| `未知作者的魔塔/改打毛！` | `medium` | 125 | 0 | `10000/200/200/0` | **unsolved** | - | 8.86 | goal=strongest_top_floor, near_prog=104, near_hp=4414 |
| `已知作者的魔塔/伋 - 蓝色魔塔` | `medium` | 127 | 1 | `500/200/100/1000` | **invalid_static** | - | 0.0 | health_check:goal_unreachable |
| `未知作者的魔塔/雪莲魔塔` | `medium` | 130 | 2 | `1000/10/10/0` | **solved** (PASS) | 2167 (23) | 8.46 | goal=explicit_boss; shops=2/0; 购:+3攻x28, 钥匙x5, +350血x3, +3防x3; 雪莲魔王x1=3010, 雪莲剑士:128x5=1906, 雪莲骷髅x18=1574, 雪莲骑士:512x3=1372 |
| `已知作者的魔塔/初晴_后雨windy - 黑暗·神秘阁楼` | `medium` | 131 | 1 | `1000/10/10/0` | **unsolved** | - | 15.0 | goal=explicit_boss, near_prog=224, near_hp=1045, reach_shops=[0], near_stats=184/126/5G/0XP, dw=1 |
| `未知作者的魔塔/魔塔样板7630(1)` | `medium` | 139 | 1 | `1000/10/10/0` | **solved** (PASS) | 10775 (955) | 15.01 | goal=strongest_top_floor; shops=1/0; 初级法师x22=190, 中级法师x6=180, 红史莱姆x20=144, 绿史莱姆x16=139 |
| `未知作者的魔塔/AA魔塔10层正式版` | `medium` | 142 | 6 | `1000/10/10/0` | **solved** (PASS) | 313 (1) | 7.51 | goal=explicit_goal; shops=6/0; 购:+4攻x25, +2防x23, +15攻x14, +1500血x6, +3攻x5, +1攻x4, +6攻x3, +800血x3, +4防x2, +500血x2, 钥匙x2, +125血x1, +400血x1; 魔王x1=4580, 史莱姆人x13=2564, 丧尸士兵x10=2296, 战士x8=2270 |
| `已知作者的魔塔/挖出兔宝宝 - 拯救小明` | `medium` | 145 | 3 | `1000/10/10/0` | **solved** (PASS) | 12067 (1) | 10.93 | goal=explicit_goal; shops=3/0; 购:+4防x49, +4攻x17, +6攻/+6防/+600血x13, 钥匙x8, +600血x2; 骑士x1=9685, 骷髅人x23=2411, 黑头怪x10=1352, 骷髅士兵x14=750 |
| `已知作者的魔塔/时光无限停止 - 剑域` | `medium` | 148 | 0 | `1000/10/10/0` | **invalid_static** | - | 0.0 | health_check:goal_unreachable |
| `已知作者的魔塔/我爱魔塔吧 - 魔灵神塔第一部` | `medium` | 154 | 1 | `100/9/9/0` | **invalid_static** | - | 0.0 | health_check:goal_unreachable |
| `已知作者的魔塔/结界卫兵 - 魔塔——拯救小亮` | `medium` | 154 | 5 | `1000/10/10/0` | **solved** (PASS) | 450 (25) | 13.95 | goal=explicit_goal; shops=5/0; 购:+4攻x84, +5攻/+5防/+500血x13, +4防x3, +400血x2, 钥匙x2; 魔王x1=6160, 骷髅队长x1=3740, 高级巫师:64x6=2200, 黑史莱姆x10=1518 |
| `已知作者的魔塔/飞舞的小毬 - 听雨之城` | `medium` | 173 | 0 | `100/0/0/0` | **invalid_static** | - | 0.0 | health_check:goal_unreachable |
| `已知作者的魔塔/魔羊羊1 - 兔魔塔/魔羊羊1 - 兔魔塔` | `medium` | 177 | 1 | `100/1/1/0` | **solved** (PASS) | 381 (2) | 5.17 | goal=strongest_top_floor; shops=1/0; 购:+1攻x24, +1防x7, +200血x5; 法师英才:64x12=2392, 魔法督导:64x1=2117, 铁拳兵x7=1342, 初级卫兵x13=490 |
| `已知作者的魔塔/925slm_jl - 拍拍运-10层正式版` | `medium` | 181 | 0 | `1000/100/100/0` | **solved** (PASS) | 5143 (14) | 15.0 | goal=explicit_boss; shops=0/0; 庄佳x1=300000, 魔运x1=63000, 我赢了x12=58975, 无限运x11=58855 |
| `已知作者的魔塔/逆徊十六天 - ETD改塔v1.0（红海）` | `medium` | 187 | 3 | `500/15/10/0` | **solved** (PASS) | 18276 (500) | 15.11 | goal=strongest_top_floor; shops=3/0; 购:钥匙x17; 双手剑士x33=15120, 高级卫兵x33=12469, 复仇者x4=7936, 老人x1=6908 |
| `已知作者的魔塔/红魔圣帝 - 神秘魔塔世界10` | `medium` | 189 | 0 | `500/200/100/1000` | **unsolved** | - | 0.13 | goal=strongest_top_floor, near_prog=0, near_hp=None, ign_lv=9, dw=4 |
| `未知作者的魔塔/000魔塔` | `medium` | 205 | 2 | `1000/10/10/0` | **solved** (PASS) | 1267 (44) | 15.01 | goal=explicit_boss; shops=2/0; 购:+2攻x33, +1攻x4, +300血x2; 蓝衣警卫:64x41=5705, 绿衣警卫:64x19=5250, 麻衣法师:64x12=3412, 绿头怪x30=1671 |
| `未知作者的魔塔/一个简单到爆的魔塔` | `medium` | 214 | 0 | `100/1/0/0` | **unsolved** | - | 14.71 | goal=strongest_top_floor, near_prog=194, near_hp=790, dw=5 |
| `已知作者的魔塔/红魔圣帝 - 七彩vs中级` | `medium` | 222 | 1 | `500/200/100/1000` | **solved** (PASS) | 11025 (500) | 15.06 | goal=strongest_top_floor; shops=1/0; 购:+400血x6 |
| `未知作者的魔塔/方方魔塔` | `medium` | 271 | 3 | `1000/10/10/0` | **unsolved** | - | 15.0 | goal=boss_name, near_prog=333, near_hp=285, reach_shops=[0, 1, 2], near_stats=138/126/1G/0XP, dw=7 |
| `已知作者的魔塔/ichbinsehrdick - 巴别塔` | `medium` | 273 | 1 | `700/10/10/0` | **unsolved** | - | 15.0 | goal=explicit_boss, near_prog=235, near_hp=8, reach_shops=[0], near_stats=103/46/40G/0XP |
| `已知作者的魔塔/sxdan - 用鼠标控制的魔塔` | `large` | 0 | 0 | `-` | **unsupported** | - | 0.0 | Tower contains autonomous moving events |
| `已知作者的魔塔/ji00003924 - 飒吧人大作战` | `large` | 330 | 0 | `1000/10/10/10` | **unsolved** | - | 4.07 | goal=explicit_boss, near_prog=48, near_hp=206, dw=7 |
| `已知作者的魔塔/愛缘 - 魔塔——拯救小红` | `large` | 356 | 5 | `1000/10/10/0` | **unsolved** | - | 15.0 | goal=explicit_goal, near_prog=278, near_hp=1642, reach_shops=[0, 1, 2], near_stats=250/116/38G/29XP |
| `已知作者的魔塔/结界卫兵 - 魔塔——寻找10000元` | `large` | 424 | 6 | `1000/10/10/0` | **unsolved** | - | 15.0 | goal=explicit_goal, near_prog=270, near_hp=1962, reach_shops=[0, 1, 2, 3], near_stats=280/87/157G/40XP |
| `已知作者的魔塔/Wangdi96513 - 连击大冒险/Wangdi96513 - 连击大冒险1（删掉作弊宝石）` | `large` | 455 | 4 | `300/5/0/0` | **invalid_static** | - | 0.0 | health_check:goal_unreachable |
| `已知作者的魔塔/Wangdi96513 - 连击大冒险/Wangdi96513 - 连击大冒险1` | `large` | 455 | 4 | `100/2/0/0` | **invalid_static** | - | 0.0 | health_check:goal_unreachable |
| `已知作者的魔塔/Wangdi96513 - 连击大冒险/Wangdi96513 - 连击大冒险1（疑似被修改）` | `large` | 455 | 4 | `100/2/0/0` | **duplicate** | - | 0.0 | 同构镜像于 `已知作者的魔塔/Wangdi96513 - 连击大冒险/Wangdi96513 - 连击大冒险1` |
| `未知作者的魔塔/魔塔十一` | `large` | 466 | 1 | `500/200/100/1000` | **unsolved** | - | 0.69 | goal=boss_name, near_prog=2, near_hp=500, reach_shops=[], near_stats=200/103/8G/1XP, dw=67 |
