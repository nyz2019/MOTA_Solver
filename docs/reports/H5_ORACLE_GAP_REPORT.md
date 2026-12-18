# H5mota 离线榜首标尺与零泄露差距对标报告

## 一、对标总览与防作弊隔离声明

- **物理隔离契约**：求解内核（`static_solver` / `s2_accel` / `ir` / `rust_core` / `mota_rs`）零读取榜首标尺；本报告全部对标指标均在求解与 `verify_records(require_economy=True)` 彻底完成后离线计算。
- 标尺库收录塔数：**11**（当前筛查对齐条目：**11**，静态可建模塔：**7**）
- 对标状态统计：`OPTIMAL_MATCH` **1**，`SUBOPTIMAL_GAP` **4**，`UNSOLVED_TARGET` **2**，`blocked_with_oracle` **3**，`pending_score` **1**

## 二、静态塔求解与榜首差距明细

| 标识 | 标题 | 分级 | 对齐难度 | 求解状态 / 出塔 HP | 榜首标尺分 | 达成率 / 差距 | 对标判定 | 未通塔前沿诊断 |
| :--- | :--- | :--- | :--- | :--- | ---: | :--- | :--- | :--- |
| `h5mota_24` | 24层魔塔 | `S1_classic_static` | `default` | `verified` / **27336**（最低 1，857 步） | 361827（21层结局（生命）） | 7.6%（差 334491） | `SUBOPTIMAL_GAP` | — |
| `h5mota_wucengxiaota` | 5层小塔 | `S2_spatial_or_tool_static` | `Normal` | `no_solution_within_budget`（15s） | 13021（太强了！） | — | `UNSOLVED_TARGET` | near_req=143/440, near_hp=115 (ATK=32/DEF=25/MDEF=22, hatred=275) |
| `h5mota_zhlxxttwo` | 转换练习小塔2 | `S0_pure_static` | `default` | `verified` / **10**（最低 4，176 步） | 10（完成练习） | 100.0%（差 0） | `OPTIMAL_MATCH` | — |
| `h5mota_Hedgehogqinmin1` | 小刺猬亲民塔1 | `S0_pure_static` | `Blind` | `verified` / **148**（最低 100，112 步） | 157（YouWin!） | 94.3%（差 9） | `SUBOPTIMAL_GAP` | — |
| `h5mota_point_practice` | 加点练习小塔 | `S2_spatial_or_tool_static` | `Easy` | `verified` / **97000000523**（最低 19，179 步） | 99000000001 | 98.0%（差 1999999478） | `SUBOPTIMAL_GAP` | — |
| `h5mota_zhlx10` | 转换练习小塔10 | `S1_classic_static` | `default` | `no_solution_within_budget`（15s） | 901 | — | `UNSOLVED_TARGET` | near_req=247/438, near_hp=3712 (ATK=155/DEF=110/MDEF=74) |
| `h5mota_jdst` | 简单水塔 | `S2_spatial_or_tool_static` | `Easy` | `verified` / **1257**（最低 24，99 步） | 3719（击败boss） | 33.8%（差 2462） | `SUBOPTIMAL_GAP` | — |

## 三、标尺库指纹与录入台账（全量）

| 标识 | 标题 | 划分 (`split`) | 脚本指纹 (`project_sha256` 前12位) | 可用难度 | 已录入标尺条数 |
| :--- | :--- | :--- | :--- | :--- | ---: |
| `FishieJ__OneStepToHell` | 一夜登天！ | `calibration` | `d364bd391609` | Blind, Easy, Hard | 13/13 |
| `ckcz123__mota-js` | 魔塔样板 | `calibration` | `847aa524111c` | Easy, Normal, Hard | 0/3 |
| `h5mota_24` | 24层魔塔 | `calibration` | `9f35b434611c` | default | 31/31 |
| `h5mota_51` | 50层魔塔 | `calibration` | `18095abbea71` | default | 69/69 |
| `h5mota_5cengxiaota9` | 5层小塔9 | `calibration` | `4221d80395bc` | Looming, Haunting | 2/2 |
| `h5mota_Hedgehogqinmin1` | 小刺猬亲民塔1 | `calibration` | `ad0b25556d24` | Blind, Easy, Normal | 3/3 |
| `h5mota_jdst` | 简单水塔 | `calibration` | `218633e41c7a` | Easy, Normal | 2/2 |
| `h5mota_point_practice` | 加点练习小塔 | `calibration` | `082619c25e4d` | Easy | 1/1 |
| `h5mota_wucengxiaota` | 5层小塔 | `calibration` | `dfb1f29da166` | Easy, Normal, Hard, Hell | 1/4 |
| `h5mota_zhlx10` | 转换练习小塔10 | `calibration` | `2b8d020af4c2` | default | 1/1 |
| `h5mota_zhlxxttwo` | 转换练习小塔2 | `calibration` | `29f491d3f554` | default | 1/1 |
