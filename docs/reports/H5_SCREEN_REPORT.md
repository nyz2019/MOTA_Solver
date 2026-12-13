# H5mota (mota-js) 静态筛选与阻塞归因报告

## 一、筛选汇总

- 扫描项目总数：**11**
- `S0_pure_static`：**2**
- `S1_classic_static`：**2**
- `S2_gimmick_or_unsupported`：**4**
- 阶段：`full` 6，`prescreen` 2，`phase_a_error` 3
- `prescreen` 为阶段 A 拒绝，`phase_a_error` / `phase_b_error` 为抓取失败，`full` 已运行完整静态筛查。
- 阶段 A 的怪物表预警保存在 JSON 的 `enemy_table_warnings`。阶段 B 按楼层实际放置判定阻塞。

## 二、主要阻塞原因分布

| 阻塞类别 / 脚本 | 数量 |
| :--- | ---: |
| `fetch_error` | 3 |
| `unsupported_enemy` | 1 |
| `custom_combat_formula:plugins.js` | 1 |
| `nonstandard_gimmick:plugins.js` | 1 |
| `dynamic_event` | 1 |

## 三、逐塔筛选明细

| 目标 | 阶段 | 分级 | 层数 | 怪物总数 | 商店 | 阻塞 / 说明 | 试解 |
| :--- | :--- | :--- | ---: | ---: | ---: | :--- | :--- |
| `ckcz123__mota-js` | `full` | `S2_gimmick_or_unsupported` | 4 | 1 | 0 | unsupported_enemy:floors/sample0.js (2,0) enemy redWizard: special [15] cannot be modeled by IR | — |
| `FishieJ__OneStepToHell` | `prescreen` | `S2_gimmick_or_unsupported` | — | — | — | custom_combat_formula:plugins.js: plugin 'init' overrides combat/damage hook 'checkBlock' | — |
| `h5mota_51` | `prescreen` | `S2_gimmick_or_unsupported` | — | — | — | nonstandard_gimmick:plugins.js: unrecognized body for plugin 'statusBar' | — |
| `h5mota_24` | `full` | `S1_classic_static` | 27 | 245 | 6 | shops=6 | `no_solution_within_budget`（预算 15s） |
| `h5mota_wucengxiaota` | `phase_a_error` | — | — | — | — | fetch_error:data.js: Missing cached file D:\开发\魔塔\datasets\local\h5_corpus\h5mota_wucengxiaota\project\data.js | — |
| `h5mota_5cengxiaota9` | `phase_a_error` | — | — | — | — | fetch_error:data.js: Missing cached file D:\开发\魔塔\datasets\local\h5_corpus\h5mota_5cengxiaota9\project\data.js | — |
| `h5mota_zhlxxttwo` | `full` | `S0_pure_static` | 4 | 45 | 0 | — | `verified`（预算 15s），出塔 HP 10，最低 HP 4，176 条回放记录 |
| `h5mota_Hedgehogqinmin1` | `full` | `S0_pure_static` | 5 | 55 | 0 | — | `verified`（预算 15s），难度 Blind，出塔 HP 119，最低 HP 100，110 条回放记录 |
| `h5mota_point_practice` | `phase_a_error` | — | — | — | — | fetch_error:data.js: Missing cached file D:\开发\魔塔\datasets\local\h5_corpus\h5mota_point_practice\project\data.js | — |
| `h5mota_zhlx10` | `full` | `S1_classic_static` | 12 | 134 | 2 | shops=2 | `verified`（预算 15s），出塔 HP 6116，最低 HP 35，438 条回放记录 |
| `h5mota_jdst` | `full` | `S2_gimmick_or_unsupported` | 1 | 6 | 0 | dynamic_event:floors/MT0.js (6,1): script or movement restriction on tile 'lavaNet' | — |
