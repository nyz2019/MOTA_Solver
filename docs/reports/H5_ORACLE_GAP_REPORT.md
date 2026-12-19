# H5mota 离线榜首标尺与零泄露差距对标报告

## 一、对标总览与防作弊隔离声明

- **物理隔离契约**：求解内核（`static_solver` / `s2_accel` / `lns_polish` / `h5_spatial_tools` / `ir` / `rust_core` / `mota_rs`）零读取榜首标尺；本报告全部对标指标均在求解与 `verify_records(require_economy=True)` 彻底完成后离线计算。
- 标尺库收录塔数：**31**（当前筛查对齐条目：**31**，静态可建模塔：**28**）
- 对标状态统计：`OPTIMAL_MATCH` **3**，`SUBOPTIMAL_GAP` **3**，`UNSOLVED_TARGET` **22**，`blocked_with_oracle` **2**，`pending_score` **1**

| 数据集划分 (`split`) | 静态塔数 | 通关数 / 通关率 | 有效达成率样本 | 中位榜首达成率 | 平均榜首达成率 | `OVER_ORACLE_ALERT` |
| :--- | ---: | :--- | ---: | ---: | ---: | ---: |
| `calibration`（校准集） | 18 | 6/18 (33.3%) | 6 | 99.0% | 73.2% | 0 |
| `holdout`（留出盲测集） | 10 | 0/10 (0.0%) | 0 | — | — | 0 |
| **全部静态集（合计）** | 28 | 6/28 (21.4%) | 6 | 99.0% | 73.2% | 0 |

## 二、静态塔求解与榜首差距明细

| 标识 | 标题 | 划分 | 分级 | 对齐难度 | 求解状态 / 出塔 HP | 榜首标尺分 | 达成率 / 差距 | 对标判定 | 未通塔前沿诊断 |
| :--- | :--- | :--- | :--- | :--- | :--- | ---: | :--- | :--- | :--- |
| `h5mota_51` | 50层魔塔 | `calibration` | `S2_spatial_or_tool_static` | `default` | `no_solution_within_budget`（15s） | 10180268（特性版-疯狂加血模式-NE（最高血量）） | — | `UNSOLVED_TARGET` | near_req=51/2934, near_hp=106 (ATK=22/DEF=12/MDEF=0) |
| `h5mota_24` | 24层魔塔 | `calibration` | `S1_classic_static` | `default` | `verified` / **27336**（最低 1，859 步） | 361827（21层结局（生命）） | 7.6%（差 334491） | `SUBOPTIMAL_GAP` | — |
| `h5mota_wucengxiaota` | 5层小塔 | `calibration` | `S2_spatial_or_tool_static` | `Normal` | `no_solution_within_budget`（15s） | 13021（太强了！） | — | `UNSOLVED_TARGET` | near_req=229/440, near_hp=1569 (ATK=39/DEF=32/MDEF=38, hatred=480) |
| `h5mota_zhlxxttwo` | 转换练习小塔2 | `calibration` | `S0_pure_static` | `default` | `verified` / **10**（最低 4，176 步） | 10（完成练习） | 100.0%（差 0） | `OPTIMAL_MATCH` | — |
| `h5mota_Hedgehogqinmin1` | 小刺猬亲民塔1 | `calibration` | `S0_pure_static` | `Normal` | `verified` / **9**（最低 6，111 步） | 9（YouWin!） | 100.0%（差 0） | `OPTIMAL_MATCH` | — |
| `h5mota_point_practice` | 加点练习小塔 | `calibration` | `S2_spatial_or_tool_static` | `Easy` | `verified` / **97000000523**（最低 19，179 步） | 99000000001 | 98.0%（差 1999999478） | `SUBOPTIMAL_GAP` | — |
| `h5mota_zhlx10` | 转换练习小塔10 | `calibration` | `S1_classic_static` | `default` | `no_solution_within_budget`（15s） | 901 | — | `UNSOLVED_TARGET` | near_req=235/438, near_hp=205 (ATK=134/DEF=122/MDEF=50) |
| `h5mota_jdst` | 简单水塔 | `calibration` | `S2_spatial_or_tool_static` | `Easy` | `verified` / **1257**（最低 24，99 步） | 3719（击败boss） | 33.8%（差 2462） | `SUBOPTIMAL_GAP` | — |
| `h5mota_A001Laboratory` | A001实验室 | `calibration` | `S0_pure_static` | `Easy` | `verified` / **291**（最低 21，103 步） | 291 | 100.0%（差 0） | `OPTIMAL_MATCH` | — |
| `h5mota_GLWsmallmotathree` | GLW小塔3 | `holdout` | `S2_spatial_or_tool_static` | `default` | `no_solution_within_budget`（15s） | 25（胜利） | — | `UNSOLVED_TARGET` | near_req=45/127, near_hp=1596 (ATK=16/DEF=8/MDEF=10) |
| `h5mota_HelpSkylink` | 拯救Skylink | `holdout` | `S0_pure_static` | `default` | `no_solution_within_budget`（15s） | 56（拯救成功） | — | `UNSOLVED_TARGET` | near_req=51/131, near_hp=676 (ATK=17/DEF=6/MDEF=35) |
| `h5mota_Helpchunfeng` | 拯救纯封 | `calibration` | `S2_spatial_or_tool_static` | `default` | `no_solution_within_budget`（15s） | 952（得救了） | — | `UNSOLVED_TARGET` | near_req=53/122, near_hp=5651 (ATK=18/DEF=15/MDEF=25) |
| `h5mota_Helpgyq` | 拯救绿gyq | `holdout` | `S2_spatial_or_tool_static` | `default` | `no_solution_within_budget`（15s） | 294（得救了） | — | `UNSOLVED_TARGET` | near_req=50/200, near_hp=1918 (ATK=14/DEF=17/MDEF=15) |
| `h5mota_Helpxksgz` | 拯救虚空收割者 | `calibration` | `S0_pure_static` | `default` | `no_solution_within_budget`（15s） | 21（得救了） | — | `UNSOLVED_TARGET` | near_req=59/134, near_hp=965 (ATK=17/DEF=10/MDEF=45) |
| `h5mota_jdxt` | 加点小塔 | `calibration` | `S2_spatial_or_tool_static` | `default` | `no_solution_within_budget`（15s） | 182（win） | — | `UNSOLVED_TARGET` | near_req=66/217, near_hp=473 (ATK=40/DEF=17/MDEF=180) |
| `h5mota_mt0115` | 拯救Sunumbrella | `holdout` | `S2_spatial_or_tool_static` | `default` | `no_solution_within_budget`（15s） | 13（得救了） | — | `UNSOLVED_TARGET` | near_req=47/129, near_hp=1625 (ATK=20/DEF=12/MDEF=30) |
| `h5mota_mt01151` | 逆向拯救Sunumbrella | `calibration` | `S2_spatial_or_tool_static` | `default` | `no_solution_within_budget`（15s） | 1（得救了） | — | `UNSOLVED_TARGET` | near_req=46/128, near_hp=2042 (ATK=20/DEF=12/MDEF=30) |
| `h5mota_mt0116` | 拯救白切鸡 | `holdout` | `S2_spatial_or_tool_static` | `default` | `no_solution_within_budget`（15s） | 33（得救了） | — | `UNSOLVED_TARGET` | near_req=46/126, near_hp=1330 (ATK=21/DEF=12/MDEF=24) |
| `h5mota_mt0138` | 从下面拯救Sunumbrella | `calibration` | `S2_spatial_or_tool_static` | `default` | `no_solution_within_budget`（15s） | 70（得救了） | — | `UNSOLVED_TARGET` | near_req=49/132, near_hp=1407 (ATK=20/DEF=13/MDEF=36, hatred=14) |
| `h5mota_sancengxiuxianxiaota` | 三层休闲小塔 | `holdout` | `S2_spatial_or_tool_static` | `Easy` | `no_solution_within_budget`（15s） | 1043（you win!） | — | `UNSOLVED_TARGET` | near_req=28/288, near_hp=522 (ATK=9/DEF=6/MDEF=0) |
| `h5mota_xt6171` | 小转换练习小塔3 | `calibration` | `S2_spatial_or_tool_static` | `default` | `no_solution_within_budget`（15s） | 1（很简单） | — | `UNSOLVED_TARGET` | near_req=42/82, near_hp=3765 (ATK=17/DEF=15/MDEF=32) |
| `h5mota_yasyMiniTower3` | yasy的水塔3 | `holdout` | `S2_spatial_or_tool_static` | `SuperEasy` | `no_solution_within_budget`（15s） | 1（轻松过关） | — | `UNSOLVED_TARGET` | near_req=51/120, near_hp=206 (ATK=17/DEF=16/MDEF=80, hatred=140) |
| `h5mota_ycxsttwo_bjbf` | 一层小水塔2 | `calibration` | `S2_spatial_or_tool_static` | `water` | `no_solution_within_budget`（15s） | 3533（打败超大刺猬！） | — | `UNSOLVED_TARGET` | near_req=30/126, near_hp=14051 (ATK=15/DEF=24/MDEF=0, hatred=12) |
| `h5mota_zhlxxt` | 转换练习小塔 | `holdout` | `S0_pure_static` | `default` | `no_solution_within_budget`（15s） | 12（完成练习） | — | `UNSOLVED_TARGET` | near_req=146/217, near_hp=2217 (ATK=43/DEF=42/MDEF=80) |
| `h5mota_zhlxxtthree` | 转换练习小塔3 | `calibration` | `S0_pure_static` | `default` | `no_solution_within_budget`（15s） | 3（完成练习） | — | `UNSOLVED_TARGET` | near_req=132/263, near_hp=3204 (ATK=83/DEF=83/MDEF=100) |
| `h5mota_zjfy3` | 拯救yf | `holdout` | `S2_spatial_or_tool_static` | `default` | `no_solution_within_budget`（15s） | 1 | — | `UNSOLVED_TARGET` | near_req=49/307, near_hp=297 (ATK=42/DEF=16/MDEF=70) |
| `h5mota_zjnzj` | 拯救年终奖 | `calibration` | `S2_spatial_or_tool_static` | `default` | `no_solution_within_budget`（15s） | 1（年终奖大大的） | — | `UNSOLVED_TARGET` | near_req=49/124, near_hp=1595 (ATK=19/DEF=14/MDEF=20, hatred=45) |
| `h5mota_zjtls` | 拯救吉拉米苏 | `holdout` | `S2_spatial_or_tool_static` | `default` | `no_solution_within_budget`（15s） | 58 | — | `UNSOLVED_TARGET` | near_req=50/151, near_hp=47 (ATK=47/DEF=37/MDEF=0) |

## 三、标尺库指纹与录入台账（全量）

| 标识 | 标题 | 划分 (`split`) | 脚本指纹 (`project_sha256` 前12位) | 可用难度 | 已录入标尺条数 |
| :--- | :--- | :--- | :--- | :--- | ---: |
| `FishieJ__OneStepToHell` | 一夜登天！ | `calibration` | `d364bd391609` | Blind, Easy, Hard | 13/13 |
| `ckcz123__mota-js` | 魔塔样板 | `calibration` | `847aa524111c` | Easy, Normal, Hard | 0/3 |
| `h5mota_24` | 24层魔塔 | `calibration` | `9f35b434611c` | default | 31/31 |
| `h5mota_51` | 50层魔塔 | `calibration` | `18095abbea71` | default | 69/69 |
| `h5mota_5cengxiaota9` | 5层小塔9 | `calibration` | `4221d80395bc` | Looming, Haunting | 2/2 |
| `h5mota_A001Laboratory` | A001实验室 | `calibration` | `a6b836b7a571` | Easy | 1/1 |
| `h5mota_GLWsmallmotathree` | GLW小塔3 | `holdout` | `d967d8a1bf73` | default | 1/1 |
| `h5mota_Hedgehogqinmin1` | 小刺猬亲民塔1 | `calibration` | `ad0b25556d24` | Blind, Easy, Normal | 3/3 |
| `h5mota_HelpSkylink` | 拯救Skylink | `holdout` | `86cc9e3e7b7a` | default | 1/1 |
| `h5mota_Helpchunfeng` | 拯救纯封 | `calibration` | `199d7e242016` | default | 1/1 |
| `h5mota_Helpgyq` | 拯救绿gyq | `holdout` | `56693de10ca5` | default | 1/1 |
| `h5mota_Helpxksgz` | 拯救虚空收割者 | `calibration` | `8e4a3dc09e4e` | default | 1/1 |
| `h5mota_jdst` | 简单水塔 | `calibration` | `218633e41c7a` | Easy, Normal | 2/2 |
| `h5mota_jdxt` | 加点小塔 | `calibration` | `8af994187096` | default | 1/1 |
| `h5mota_mt0115` | 拯救Sunumbrella | `holdout` | `4742091ddfed` | default | 1/1 |
| `h5mota_mt01151` | 逆向拯救Sunumbrella | `calibration` | `72d8a182078d` | default | 1/1 |
| `h5mota_mt0116` | 拯救白切鸡 | `holdout` | `dd3a905fba4e` | default | 1/1 |
| `h5mota_mt0138` | 从下面拯救Sunumbrella | `calibration` | `31d9f76d3f0b` | default | 1/1 |
| `h5mota_point_practice` | 加点练习小塔 | `calibration` | `082619c25e4d` | Easy | 1/1 |
| `h5mota_sancengxiuxianxiaota` | 三层休闲小塔 | `holdout` | `f5e4bee64aad` | Easy | 1/1 |
| `h5mota_wucengxiaota` | 5层小塔 | `calibration` | `dfb1f29da166` | Easy, Normal, Hard, Hell | 1/4 |
| `h5mota_xt6171` | 小转换练习小塔3 | `calibration` | `6afa9b744d8b` | default | 1/1 |
| `h5mota_yasyMiniTower3` | yasy的水塔3 | `holdout` | `273eb0eec571` | SuperEasy | 1/1 |
| `h5mota_ycxsttwo_bjbf` | 一层小水塔2 | `calibration` | `62af02e480b5` | water | 1/1 |
| `h5mota_zhlx10` | 转换练习小塔10 | `calibration` | `2b8d020af4c2` | default | 1/1 |
| `h5mota_zhlxxt` | 转换练习小塔 | `holdout` | `67a013b5f74f` | default | 1/1 |
| `h5mota_zhlxxtthree` | 转换练习小塔3 | `calibration` | `8e585b281686` | default | 1/1 |
| `h5mota_zhlxxttwo` | 转换练习小塔2 | `calibration` | `29f491d3f554` | default | 1/1 |
| `h5mota_zjfy3` | 拯救yf | `holdout` | `014f2003c774` | default | 1/1 |
| `h5mota_zjnzj` | 拯救年终奖 | `calibration` | `22f5c08699fc` | default | 1/1 |
| `h5mota_zjtls` | 拯救吉拉米苏 | `holdout` | `626884861378` | default | 1/1 |
