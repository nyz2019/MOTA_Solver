# H5mota (mota-js) 静态筛选与阻塞归因报告

## 一、筛选汇总

- 扫描项目总数：**11**
- `S0_pure_static`：**2**
- `S1_classic_static`：**1**
- `S2_gimmick_or_unsupported`：**8**
- 阶段：`full` 5，`prescreen` 6
- `prescreen` 为阶段 A 拒绝，`phase_a_error` / `phase_b_error` 为抓取失败，`full` 已运行完整静态筛查。
- 阶段 A 的怪物表预警保存在 JSON 的 `enemy_table_warnings`。阶段 B 按楼层实际放置判定阻塞。

## 二、主要阻塞原因分布

| 阻塞类别 / 脚本 | 数量 |
| :--- | ---: |
| `nonstandard_gimmick:plugins.js` | 5 |
| `unsupported_enemy` | 2 |
| `custom_combat_formula:functions.js` | 1 |

## 三、拒绝的 `functions.js` 哈希

| SHA-256 | 项目数 | 示例项目 |
| :--- | ---: | :--- |
| `b71b87e404e5c975595576fc109867b52c449dfbb6ac5b2bb1c7719188fef1a3` | 1 | `h5mota_point_practice` |

## 四、逐塔筛选明细

| 目标 | 阶段 | 分级 | 层数 | 怪物总数 | 商店 | 阻塞 / 说明 | 试解 |
| :--- | :--- | :--- | ---: | ---: | ---: | :--- | :--- |
| `ckcz123__mota-js` | `full` | `S2_gimmick_or_unsupported` | 4 | 1 | 0 | unsupported_enemy:floors/sample0.js (2,0) enemy redWizard: special [15] cannot be modeled by IR | — |
| `FishieJ__OneStepToHell` | `prescreen` | `S2_gimmick_or_unsupported` | — | — | — | nonstandard_gimmick:plugins.js: unrecognized body for plugin 'init' | — |
| `h5mota_51` | `prescreen` | `S2_gimmick_or_unsupported` | — | — | — | nonstandard_gimmick:plugins.js: unrecognized body for plugin 'init' | — |
| `h5mota_24` | `prescreen` | `S2_gimmick_or_unsupported` | — | — | — | nonstandard_gimmick:plugins.js: unrecognized body for plugin '函数覆写' | — |
| `h5mota_wucengxiaota` | `prescreen` | `S2_gimmick_or_unsupported` | — | — | — | nonstandard_gimmick:plugins.js: unrecognized body for plugin 'itemShop' | — |
| `h5mota_5cengxiaota9` | `prescreen` | `S2_gimmick_or_unsupported` | — | — | — | nonstandard_gimmick:plugins.js: unrecognized body for plugin 'removeMap' | — |
| `h5mota_zhlxxttwo` | `full` | `S0_pure_static` | 4 | 45 | 0 | — | `verified`（预算 15s），出塔 HP 10，最低 HP 4，176 条回放记录 |
| `h5mota_Hedgehogqinmin1` | `full` | `S0_pure_static` | 5 | 55 | 0 | — | `verified`（预算 15s），难度 Blind，出塔 HP 119，最低 HP 100，110 条回放记录 |
| `h5mota_point_practice` | `prescreen` | `S2_gimmick_or_unsupported` | — | — | — | custom_combat_formula:functions.js: beforeBattle in unrecognized script | — |
| `h5mota_zhlx10` | `full` | `S1_classic_static` | 12 | 134 | 2 | shops=2 | `verified`（预算 15s），出塔 HP 6524，最低 HP 1，435 条回放记录 |
| `h5mota_jdst` | `full` | `S2_gimmick_or_unsupported` | 1 | 2 | 0 | unsupported_enemy:floors/MT0.js (1,0) enemy frostBat: special [11] cannot be modeled by IR | — |
