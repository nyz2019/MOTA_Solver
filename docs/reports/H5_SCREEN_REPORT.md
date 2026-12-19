# H5mota (mota-js) 静态筛选与阻塞归因报告

## 一、筛选汇总

- 扫描项目总数：**31**
- `S0_pure_static`：**5**
- `S1_classic_static`：**2**
- `S2_spatial_or_tool_static`：**21**
- `S2_gimmick_or_unsupported`：**3**
- 阶段：`full` 30，`prescreen` 1
- `prescreen` 为阶段 A 拒绝，`phase_a_error` / `phase_b_error` 为抓取失败，`full` 已运行完整静态筛查。
- 阶段 A 的怪物表预警保存在 JSON 的 `enemy_table_warnings`。阶段 B 按楼层实际放置判定阻塞。

## 二、主要阻塞原因分布

| 阻塞类别 / 脚本 | 数量 |
| :--- | ---: |
| `unsupported_item` | 1 |
| `custom_combat_formula:plugins.js` | 1 |
| `dynamic_event` | 1 |

## 三、逐塔筛选明细

| 目标 | 阶段 | 分级 | 层数 | 怪物总数 | 商店 | 阻塞 / 说明 | 试解 | 榜首对标 |
| :--- | :--- | :--- | ---: | ---: | ---: | :--- | :--- | :--- |
| `ckcz123__mota-js` | `full` | `S2_gimmick_or_unsupported` | 4 | 3 | 0 | unsupported_item:floors/sample0.js (9,1): usable or equippable item 'skill1' | — | 待录入 |
| `FishieJ__OneStepToHell` | `prescreen` | `S2_gimmick_or_unsupported` | — | — | — | custom_combat_formula:plugins.js: plugin 'init' overrides combat/damage hook 'getDamage' | — | 榜首 2108961231（机制未支持） |
| `h5mota_51` | `full` | `S2_spatial_or_tool_static` | 51 | 464 | 6 | shops=6，bombs=1，afterBattle_teleport=3，oneWay=2，pincer=5，tools=1，spatialTools=7 | `no_solution_within_budget`（预算 15s） | 榜首 10180268 / 未通关 (`UNSOLVED_TARGET`) |
| `h5mota_24` | `full` | `S1_classic_static` | 27 | 245 | 6 | shops=6 | `verified`（预算 15s），出塔 HP 27336，最低 HP 1，859 条回放记录 | 榜首 361827 / 达成率 7.6%（差 334491） |
| `h5mota_wucengxiaota` | `full` | `S2_spatial_or_tool_static` | 5 | 166 | 0 | lavaNet=26，zone=25，oneWay=19，pincer=28，hatred=45，snipe=9，selfDestruct=15 | `no_solution_within_budget`（预算 15s） | 榜首 13021 / 未通关 (`UNSOLVED_TARGET`) |
| `h5mota_5cengxiaota9` | `full` | `S2_gimmick_or_unsupported` | 5 | 3 | 0 | dynamic_event:floors/MT0.js (4,1): script or movement restriction on tile 'light' | — | 榜首 4658（机制未支持） |
| `h5mota_zhlxxttwo` | `full` | `S0_pure_static` | 4 | 45 | 0 | — | `verified`（预算 15s），出塔 HP 10，最低 HP 4，176 条回放记录 | 榜首 10 / 达成率 100.0% |
| `h5mota_Hedgehogqinmin1` | `full` | `S0_pure_static` | 5 | 55 | 0 | — | `verified`（预算 15s），出塔 HP 9，最低 HP 6，111 条回放记录 | 榜首 9 / 达成率 100.0% |
| `h5mota_point_practice` | `full` | `S2_spatial_or_tool_static` | 4 | 53 | 0 | afterBattle_teleport=3，addPoint=49，lifeWand=99 | `verified`（预算 15s），出塔 HP 97000000523，最低 HP 19，179 条回放记录 | 榜首 99000000001 / 达成率 98.0%（差 1999999478） |
| `h5mota_zhlx10` | `full` | `S1_classic_static` | 12 | 134 | 2 | shops=2 | `no_solution_within_budget`（预算 15s） | 榜首 901 / 未通关 (`UNSOLVED_TARGET`) |
| `h5mota_jdst` | `full` | `S2_spatial_or_tool_static` | 1 | 40 | 0 | lavaNet=4，zone=1，bombs=1 | `verified`（预算 15s），难度 Easy，出塔 HP 1257，最低 HP 24，99 条回放记录 | 榜首 3719 / 达成率 33.8%（差 2462） |
| `h5mota_A001Laboratory` | `full` | `S0_pure_static` | 1 | 48 | 0 | — | `verified`（预算 15s），出塔 HP 291，最低 HP 21，103 条回放记录 | 榜首 291 / 达成率 100.0% |
| `h5mota_GLWsmallmotathree` | `full` | `S2_spatial_or_tool_static` | 1 | 34 | 0 | bombs=2，spatialTools=1 | `no_solution_within_budget`（预算 15s） | 榜首 25 / 未通关 (`UNSOLVED_TARGET`) |
| `h5mota_HelpSkylink` | `full` | `S2_spatial_or_tool_static` | 1 | 34 | 0 | spatialTools=1 | `no_solution_within_budget`（预算 15s） | 榜首 56 / 未通关 (`UNSOLVED_TARGET`) |
| `h5mota_Helpchunfeng` | `full` | `S2_spatial_or_tool_static` | 1 | 32 | 0 | bombs=3，spatialTools=1 | `no_solution_within_budget`（预算 15s） | 榜首 952 / 未通关 (`UNSOLVED_TARGET`) |
| `h5mota_Helpgyq` | `full` | `S2_spatial_or_tool_static` | 2 | 50 | 0 | lavaNet=8，bombs=2，oneWay=4，pincer=4，snipe=4，spatialTools=2 | `no_solution_within_budget`（预算 15s） | 榜首 294 / 未通关 (`UNSOLVED_TARGET`) |
| `h5mota_Helpxksgz` | `full` | `S2_spatial_or_tool_static` | 1 | 37 | 0 | spatialTools=1 | `no_solution_within_budget`（预算 15s） | 榜首 21 / 未通关 (`UNSOLVED_TARGET`) |
| `h5mota_jdxt` | `full` | `S2_spatial_or_tool_static` | 2 | 38 | 0 | bombs=2，addPoint=37，spatialTools=2 | `no_solution_within_budget`（预算 15s） | 榜首 182 / 未通关 (`UNSOLVED_TARGET`) |
| `h5mota_mt0115` | `full` | `S2_spatial_or_tool_static` | 1 | 25 | 0 | bombs=2，spatialTools=1 | `no_solution_within_budget`（预算 15s） | 榜首 13 / 未通关 (`UNSOLVED_TARGET`) |
| `h5mota_mt01151` | `full` | `S2_spatial_or_tool_static` | 1 | 25 | 0 | bombs=3，spatialTools=1 | `no_solution_within_budget`（预算 15s） | 榜首 1 / 未通关 (`UNSOLVED_TARGET`) |
| `h5mota_mt0116` | `full` | `S2_spatial_or_tool_static` | 1 | 24 | 0 | bombs=2，spatialTools=1 | `no_solution_within_budget`（预算 15s） | 榜首 33 / 未通关 (`UNSOLVED_TARGET`) |
| `h5mota_mt0138` | `full` | `S2_spatial_or_tool_static` | 2 | 24 | 0 | bombs=2，hatred=2，spatialTools=3 | `no_solution_within_budget`（预算 15s） | 榜首 70 / 未通关 (`UNSOLVED_TARGET`) |
| `h5mota_sancengxiuxianxiaota` | `full` | `S2_spatial_or_tool_static` | 3 | 56 | 0 | lavaNet=1，pincer=6，snipe=13，spatialTools=1 | `no_solution_within_budget`（预算 15s） | 榜首 1043 / 未通关 (`UNSOLVED_TARGET`) |
| `h5mota_xt6171` | `full` | `S2_spatial_or_tool_static` | 1 | 25 | 0 | bombs=3 | `verified`（预算 15s），出塔 HP 1，最低 HP 1，65 条回放记录 | 榜首 1 / 达成率 100.0% |
| `h5mota_yasyMiniTower3` | `full` | `S2_spatial_or_tool_static` | 1 | 32 | 0 | bombs=2，oneWay=2，hatred=1，spatialTools=2 | `no_solution_within_budget`（预算 15s） | 榜首 1 / 未通关 (`UNSOLVED_TARGET`) |
| `h5mota_ycxsttwo_bjbf` | `full` | `S2_spatial_or_tool_static` | 1 | 18 | 0 | lavaNet=1，bombs=1，oneWay=11，hatred=5，spatialTools=2 | `no_solution_within_budget`（预算 15s） | 榜首 3533 / 未通关 (`UNSOLVED_TARGET`) |
| `h5mota_zhlxxt` | `full` | `S0_pure_static` | 6 | 52 | 0 | — | `no_solution_within_budget`（预算 15s） | 榜首 12 / 未通关 (`UNSOLVED_TARGET`) |
| `h5mota_zhlxxtthree` | `full` | `S0_pure_static` | 8 | 56 | 0 | — | `no_solution_within_budget`（预算 15s） | 榜首 3 / 未通关 (`UNSOLVED_TARGET`) |
| `h5mota_zjfy3` | `full` | `S2_spatial_or_tool_static` | 9 | 22 | 0 | addPoint=21，spatialTools=1 | `no_solution_within_budget`（预算 15s） | 榜首 1 / 未通关 (`UNSOLVED_TARGET`) |
| `h5mota_zjnzj` | `full` | `S2_spatial_or_tool_static` | 1 | 27 | 0 | bombs=2，hatred=2，spatialTools=1 | `no_solution_within_budget`（预算 15s） | 榜首 1 / 未通关 (`UNSOLVED_TARGET`) |
| `h5mota_zjtls` | `full` | `S2_spatial_or_tool_static` | 4 | 62 | 1 | shops=1，zone=9，pincer=4，snipe=1 | `no_solution_within_budget`（预算 15s） | 榜首 58 / 未通关 (`UNSOLVED_TARGET`) |
