# H5mota (mota-js) 静态筛选与阻塞归因报告

## 一、筛选汇总

- 扫描项目总数：**6**
- `S0_pure_static`：**0**
- `S1_classic_static`：**0**
- `S2_gimmick_or_unsupported`：**6**
- 阶段：`full` 1，`prescreen` 5
- `prescreen` 为阶段 A 拒绝，`phase_a_error` / `phase_b_error` 为抓取失败，`full` 已运行完整静态筛查。
- 阶段 A 的怪物表预警保存在 JSON 的 `enemy_table_warnings`。阶段 B 按楼层实际放置判定阻塞。

## 二、主要阻塞原因分布

| 阻塞类别 / 脚本 | 数量 |
| :--- | ---: |
| `nonstandard_gimmick:plugins.js` | 5 |
| `unsupported_enemy` | 1 |

## 三、逐塔筛选明细

| 目标 | 阶段 | 分级 | 层数 | 怪物总数 | 商店 | 阻塞 / 说明 | 试解 |
| :--- | :--- | :--- | ---: | ---: | ---: | :--- | :--- |
| `ckcz123__mota-js` | `full` | `S2_gimmick_or_unsupported` | 4 | 1 | 0 | unsupported_enemy:floors/sample0.js (2,0) enemy redWizard: special [15] cannot be modeled by IR | — |
| `FishieJ__OneStepToHell` | `prescreen` | `S2_gimmick_or_unsupported` | — | — | — | nonstandard_gimmick:plugins.js: unrecognized body for plugin 'init' | — |
| `h5mota_51` | `prescreen` | `S2_gimmick_or_unsupported` | — | — | — | nonstandard_gimmick:plugins.js: unrecognized body for plugin 'init' | — |
| `h5mota_24` | `prescreen` | `S2_gimmick_or_unsupported` | — | — | — | nonstandard_gimmick:plugins.js: unrecognized body for plugin '函数覆写' | — |
| `h5mota_wucengxiaota` | `prescreen` | `S2_gimmick_or_unsupported` | — | — | — | nonstandard_gimmick:plugins.js: unrecognized body for plugin 'itemShop' | — |
| `h5mota_5cengxiaota9` | `prescreen` | `S2_gimmick_or_unsupported` | — | — | — | nonstandard_gimmick:plugins.js: unrecognized body for plugin 'shop' | — |
