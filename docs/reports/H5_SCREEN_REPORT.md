# H5mota (mota-js) 静态筛选与阻塞归因报告

## 一、筛选汇总

- 扫描项目总数：**11**
- `S0_pure_static`：**2**
- `S1_classic_static`：**2**
- `S2_spatial_or_tool_static`：**3**
- `S2_gimmick_or_unsupported`：**4**
- 阶段：`full` 9，`prescreen` 2
- `prescreen` 为阶段 A 拒绝，`phase_a_error` / `phase_b_error` 为抓取失败，`full` 已运行完整静态筛查。
- 阶段 A 的怪物表预警保存在 JSON 的 `enemy_table_warnings`。阶段 B 按楼层实际放置判定阻塞。

## 二、主要阻塞原因分布

| 阻塞类别 / 脚本 | 数量 |
| :--- | ---: |
| `unsupported_item` | 2 |
| `custom_combat_formula:plugins.js` | 1 |
| `nonstandard_gimmick:plugins.js` | 1 |

## 三、逐塔筛选明细

| 目标 | 阶段 | 分级 | 层数 | 怪物总数 | 商店 | 阻塞 / 说明 | 试解 | 榜首对标 |
| :--- | :--- | :--- | ---: | ---: | ---: | :--- | :--- | :--- |
| `ckcz123__mota-js` | `full` | `S2_gimmick_or_unsupported` | 4 | 3 | 0 | unsupported_item:floors/sample0.js (8,1): usable or equippable item 'earthquake' | — | 待录入 |
| `FishieJ__OneStepToHell` | `prescreen` | `S2_gimmick_or_unsupported` | — | — | — | custom_combat_formula:plugins.js: plugin 'init' overrides combat/damage hook 'getDamage' | — | 榜首 2108961231（机制未支持） |
| `h5mota_51` | `prescreen` | `S2_gimmick_or_unsupported` | — | — | — | nonstandard_gimmick:plugins.js: unrecognized body for plugin 'statusBar' | — | 榜首 10180268（机制未支持） |
| `h5mota_24` | `full` | `S1_classic_static` | 27 | 245 | 6 | shops=6 | `verified`（预算 15s），出塔 HP 14180，最低 HP 1，826 条回放记录 | 榜首 361827 / 达成率 3.9%（差 347647） |
| `h5mota_wucengxiaota` | `full` | `S2_spatial_or_tool_static` | 5 | 166 | 0 | lavaNet=26，zone=25，oneWay=19，pincer=28，hatred=45，snipe=9，selfDestruct=15 | `no_solution_within_budget`（预算 15s） | 榜首 13021 / 未通关 (`UNSOLVED_TARGET`) |
| `h5mota_5cengxiaota9` | `full` | `S2_gimmick_or_unsupported` | 5 | 3 | 0 | unsupported_item:floors/MT0.js (0,1): usable or equippable item 'jumpShoes' | — | 榜首 4658（机制未支持） |
| `h5mota_zhlxxttwo` | `full` | `S0_pure_static` | 4 | 45 | 0 | — | `verified`（预算 15s），出塔 HP 10，最低 HP 4，176 条回放记录 | 榜首 10 / 达成率 100.0% |
| `h5mota_Hedgehogqinmin1` | `full` | `S0_pure_static` | 5 | 55 | 0 | — | `verified`（预算 15s），难度 Blind，出塔 HP 119，最低 HP 100，110 条回放记录 | 榜首 157 / 达成率 75.8%（差 38） |
| `h5mota_point_practice` | `full` | `S2_spatial_or_tool_static` | 4 | 53 | 0 | afterBattle_teleport=3，addPoint=49，lifeWand=99 | `verified`（预算 15s），出塔 HP 35000000065，最低 HP 2，178 条回放记录 | 榜首 99000000001 / 达成率 35.4%（差 63999999936） |
| `h5mota_zhlx10` | `full` | `S1_classic_static` | 12 | 134 | 2 | shops=2 | `verified`（预算 15s），出塔 HP 6116，最低 HP 35，438 条回放记录 | `OVER_ORACLE_ALERT`（榜首 901，超出 +5215） |
| `h5mota_jdst` | `full` | `S2_spatial_or_tool_static` | 1 | 40 | 0 | lavaNet=4，zone=1，bombs=1 | `verified`（预算 15s），难度 Easy，出塔 HP 1257，最低 HP 24，99 条回放记录 | 榜首 3719 / 达成率 33.8%（差 2462） |
