# 《王女摇篮》（C1-Relic）现有求解路线核验报告

本报告基于解包真值关卡数据库 `datasets/scarlet/levels/challenge/C1_Relic.json`（33 个可玩房间，含 Godot TileSet `relic.res` 精确通行网格）与源码级规则引擎 `scarlet/cradle_rules.py` v4（`scarlet-cradle-v4-source-verified`，全 19 种特性 0.0 MAE），对仓库内现有 4 份求解路线产物进行逐项核验。

---

## 1. 核验总览

| 产物文件 | 对应区域 | v4 回放有效性 | 路线可行性 | 数值偏差 | 核心结论 |
| :--- | :--- | :---: | :---: | :--- | :--- |
| `cradle_out/cradle_plan.json` | `Relic_00` → `Relic_01`（局部走廊） | 通过（`OPTIMAL`） | 可行 | 0（在其抽象图内） | 局部 4 怪走廊战损完全一致，但 `cradle_world.json` 遗漏 `Relic_00` 免费黄钥匙×2、魂水溶剂×1 及 `Relic_01` 其余 11 只怪与通往 `Relic_02` 传送门 |
| `fast_out/cradle_mid_plan.json` | `Relic_03` + `Relic_06`（局部 16 事件） | 通过（`OPTIMAL`） | 可行 | 0（在其抽象图内） | 与 `C1_Relic.json` 拓扑完全一致（视口平移 `dx=+5, dy=0`）；仅覆盖局部 16 事件子集，未纳入 EXP 与外部传送门 |
| `turbo_out/cradle_turbo_plan.json` | 同上 + Lower Ruins 汇总 | 通过（`OPTIMAL`） | 可行 | 0（中层子图）/ +41 HP（下层汇总） | 中层世界文件与 `fast_out/cradle_mid_world.json` 字节完全一致；下层离线汇总引用 `lower_ruins_maps_and_offline_plan.json` |
| `turbo_out/lower_ruins_maps_and_offline_plan.json` | `Relic_09` → `Relic_11` → `Relic_12`（26 步离线计划） | 通过（26/26 步存活） | 可行 | 终态 HP **325/3400** vs 声称 **284/3400**（**+41 HP**） | 图鉴显伤 11/11 怪物 0.0 MAE；存在 2 处怪物身份误标（`Relic_09 [18,12]`、`[16,5]`）、多处旧版取整差异及 `Relic_12` 1 格 `dy` 转录偏移 |

---

## 2. 逐项详细核验

### 2.1 `cradle_out/cradle_plan.json`（`cradle_upper_segment_v1`）

- **v4 精确复算结果**：`valid=True`，`status=OPTIMAL`，`cost=(243, 19)`，终态 `HP=982/1100, MP=0, key_a=1`，与原计划完全一致。
- **对照 `C1_Relic.json` 真值偏差**：
  1. **`Relic_00` 遗漏初始免费资源**：真值在 `Relic_00` 包含 2 把可直接拾取的黄钥匙（`[10, 8]`、`[14, 8]`）与 1 个 `魂水溶剂`（`[7, 7]`，`easy_only=False`），而 `cradle_world.json` 将初始 `key_a` 设为 `0` 且未建图。
  2. **`Relic_01` 拓扑裁剪**：真值 `Relic_01` 含 15 只怪物（6 只含 EXP）、4 件道具、19 个消耗品、4 扇黄门及 3 个传送门（`[12, 0] -> Relic_02`、`[6, 5] -> Relic_03`、`[12, 14] -> Relic_00`）；`cradle_world.json` 仅建模通往 `[6, 5] -> Relic_03 [7, 3]` 的 4 怪走廊，省略其余 11 只怪物（含 5 只 EXP 怪）及通往 `Relic_02` 的北向入口。
  3. **怪物命名别名**：`Relic_01 [8, 4]` 在 `C1_Relic.json` 中名称为 **暗影魇蝠**（`50/25/4/7`，`迅翼追击 20%`），原计划写作 `暗影魔蝠`（数值完全一致）。

### 2.2 `fast_out/cradle_mid_plan.json` 与 `turbo_out/cradle_turbo_plan.json`（`cradle_mid_multiroom_v2`）

- **文件一致性**：`fast_out/cradle_mid_world.json` 与 `turbo_out/cradle_turbo_world.json` 字节完全相同。
- **v4 精确复算结果**：`valid=True`，`status=OPTIMAL`，`cost=(1848, 29)`，`expanded=109542`，终态 `HP=66/1300, ATK=8, DEF=7, SHD=9, MP=1, key_a=0, flower_icon=0`，与原计划完全一致。
- **对照 `C1_Relic.json` 真值核验**：
  - 全部 16 个建模事件与 `C1_Relic.json` 中 `Relic_03`、`Relic_06` 完全匹配，局部视口坐标满足严格平移关系 `dx = +5, dy = 0`。
  - **范围局限**：仅覆盖 `Relic_03` / `Relic_06` 的局部 16 事件子集，未包含同房间剩余区域、通往 `Relic_04/05/07/08/09` 的传送门以及 EXP / 能力之种计数。

### 2.3 `turbo_out/lower_ruins_maps_and_offline_plan.json`（26 步下层离线计划）

- **图鉴与显伤核验**：文件内记录的 11 种怪物属性与 `C1_Relic.json` 完全一致，在 `CradleRuleSet` v4 下全部实现 **0.0 MAE**（其中 `成年魔蝠` 在真值中名为 **成年魇蝠**，`100/45/10/12`，`v4(SHD=90)=222`）。
- **26 步路线 v4 复算**：路线**完全可行**，26 步全部存活抵达 `Relic_12 [16, 14]`（出口 `lss [10, 13]`），但终态血量存在 **+41 HP 偏差**（v4 真值 `325/3400` vs 原计划声称 `284/3400`）。
- **偏差逐项定位**：
  1. **`Relic_09 [18, 12]`（`b_13_12`）怪物误判（+9 HP）**：`solve_lower_probe.py` 将其误标为 `boss_mummy` 并按 `max(0, 369 - shd) = 279` 计伤；真值为 **幻术士**（`120/60/15/5`，`焰火飞星 4/600`），在 `SHD=90` 下 v4 精确战损为 **270**。
  2. **`Relic_09 [16, 5]`（`b_11_5`）怪物误标（0 HP 巧合）**：原计划标为 `bat60`（`ShadowBat60`）；真值为 **幻惑魂影**（`225/20/10/15`，`虚张声势 50%`），在 `33/25/90` 下战损恰好同为 `60`。
  3. **取整规则差异（累计 +32 HP）**：`solve_lower_probe.py` 对 **成年魇蝠**（`ls_6_2`、`ls_3_6`、`ls_7_9`）逐击执行 `floor(per_hit * 0.3)`、对 **未腐残骸** 执行 `floor(raw * 1.2)` 且在 `q_dmg_heal` 中间步骤截断，而 Godot 源码实际采用 `snappedi` 与终值单次 `floor`。
  4. **`Relic_12`（`lower_south_south`）1 格 `dy` 转录偏移**：
     - `lss_6_2` → 真值 `Relic_12 [12, 2]`
     - `lss_7_5` → 真值 `Relic_12 [13, 5]`
     - `lss_6_6` → 真值 `Relic_12 [11, 7]`
     - 出口 `lss [10, 13]` → 真值 `Relic_12 [16, 14]`（通往 `Relic_13 [16, 0]`）

---

## 3. 核验结论与改进方向

1. 既有 4 份路线产物在其各自局部抽象范围内均具可行性，但在全图维度存在**局部裁剪、初始免费资源遗漏、怪物误标与取整漂移**问题。
2. 新建全图求解器 `scarlet/cradle_full_solver.py` 直接以 `C1_Relic.json`（全 33 可玩房间 + `relic.res` 精确通行网格）与 `cradle_rules.py` v4 为唯一真值源，消除上述手工抽象与坐标偏移误差。
