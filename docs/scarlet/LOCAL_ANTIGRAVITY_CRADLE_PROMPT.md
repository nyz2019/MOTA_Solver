# 交接给本机 Windows 版 Antigravity 的提示词（摇篮关卡 + 本地求解器接入）

> 将下方代码块内的全部内容直接复制发送给本机 Windows 版 Antigravity。
> 同时将仓库 `MOTA_Solver/scarlet/` 目录（仅 7 个纯 Python 文件，零第三方依赖：`__init__.py`, `context.py`, `domain.py`, `rules.py`, `solver.py`, `rule_learner.py`, `scarlet_rules.py`）复制到本地项目的 `scarlet/` 下，或让本地 Antigravity 直接从 `https://github.com/nyz2019/MOTA_Solver` 的 `scarlet/` 拉取。

```markdown
# 任务目标：利用游戏内置图鉴 + 已有 `exebox_runner.py`，在本地跑通《绯红编年史》「摇篮」区域的规则建档与精确求解

上游已根据你上一轮采集的《绯染灾变》数据，以 **0.0 MAE（4/4 训练 + 2/2 留出零误差）** 实证确认了基础战斗公式，并完成了可插拔求解器内核（位于本项目的 `scarlet/` 目录，纯 Python 标准库即可运行）。
因为《人类炼金塔》怪物特技和光环较复杂，本轮改为从最简单的 **「摇篮」** 区域切入，目标是在本地直接完成：**图鉴机制抽取 → 摇篮地图与状态采集 → 规则插件校验 → 端到端最优路线求解与游戏内实机重放验证**。

---

## 一、绝对红线（延续上一轮）

1. **禁止解密与侵入**：严禁解密 PCK / `GDEC` `.save`、严禁读写内存或注入 DLL；
2. **保护用户原存档**：1–183 号手动存档及预览必须保持 0 字节改动；单步验证优先用游戏官方 `A` / `Backspace` 撤回键，如需测试存档仅用高号空槽（195–199）；
3. **禁止猜测**：任何未在图鉴或实测截图中确认的技能/公式保持 `UNKNOWN`，不得拍脑袋填补；
4. **回传包不含版权资产**：最终回传只含纯文本 JSON / Python 规则插件 / Markdown 报告。

---

## 二、本地已具备的求解器与已验证公式（`scarlet/` 目录）

请先检查本地 `scarlet/` 目录中的核心文件（若尚未拷贝，请从 `https://github.com/nyz2019/MOTA_Solver` 的 `scarlet/` 同步）：
- `scarlet/domain.py`：不可变状态 `ScarletState`、三层属性 `StatTriple`、固定配装 `FixedLoadout`、同格多事件 `EventSpec`/`EventState`、`WorldSpec`、`PlanResult`；
- `scarlet/rules.py`：抽象 `RuleSet` 插件接口与 `UNKNOWN` 语义；
- `scarlet/solver.py`：精确 Dijkstra 求解器 `solve_exact`、小世界穷举差分 `oracle_enumerate`、独立重放 `replay_actions`；
- `scarlet/rule_learner.py`：自动符号规则拟合与留出验证 `analyze_observation_file` / `fit_combat_rules`；
- `scarlet/scarlet_rules.py`：已验证的基础战斗公式 `compute_scarlet_battle_loss`（ATB 速度行动条 + 物理抗性向下取整 + 先攻次数 + 一次性护盾 + 血池溢出与 1:1 回血）：
  - `hero_hit = floor(max(0, hero_atk - enemy_def) * (1 - enemy_phys_res) * phys_mult)`
  - `rem_hp = enemy_hp - preemptive_hits * hero_hit`
  - `enemy_attacks = max(0, ceil(ceil(rem_hp / hero_hit) * enemy_speed / hero_speed) - 1)`
  - `hp_loss = max(0, enemy_attacks * max(0, enemy_atk - hero_def) - hero_shield)`

---

## 三、本轮执行步骤（复用已跑通的 `exebox_runner.py` + `steam_f12`）

### 第 1 步：优先从游戏内置【图鉴】批量读取官方机制文本
不要靠盲试猜技能！直接启动同桌面 `ChronicleOfScarlet.exe`，打开菜单中的 **图鉴（怪物图鉴 / 技能图鉴 / 装备图鉴 / 道具图鉴）**，用 `exebox_runner.py` 翻页 + `steam_f12` 无损截帧，用你的看图能力把**摇篮区域涉及的全部条目**结构化抄录到 `cradle_out/codex_extract.json`：
- 摇篮中出现的每种怪物：`name`, `hp`, `attack`, `defense`, `speed`, `resistances`, `traits`（以及每个特技的**官方完整说明文本**）；
- 摇篮当前角色的**固定配装、武器、装备、天赋与 `Q/W/E` 主动地图技能官方完整说明文本**。

### 第 2 步：采集「摇篮」完整关卡拓扑与校验样本
1. 进入 **摇篮**（起始层/首段可通关区域），截帧记录完整房间网格（可通行格、墙体、楼梯/出口、所有怪物位置与初始叠字、门颜色、钥匙、血瓶、宝石、事件/NPC），保存为 `cradle_out/cradle_world.json`；
2. 对摇篮中出现的新怪物特技（若有）及角色 `Q/W/E` 技能，各做 **2–3 组** `截前帧 → 操作 → 截后帧 → 按 A 撤回` 对照实验，保存为 `cradle_out/cradle_observations.json`（兼容 `scarlet/rule_learner.py` 格式）。

### 第 3 步：在本地直接接入 `scarlet/` 求解器并验证
1. 运行 `scarlet/rule_learner.py` 校验 `cradle_observations.json`，确认基础战斗公式（及摇篮新增怪物特技/技能）在留出集上达到 **0.0 MAE 零误差**；
2. 编写 `cradle_out/cradle_rules.py`（继承 `scarlet.rules.RuleSet`，复用 `compute_scarlet_battle_loss` 并补充摇篮已验证特技与地图技能）；
3. 用 `scarlet.solver.solve_exact` 求解 `cradle_world.json`，输出最优路线 `cradle_out/cradle_plan.json`（确保 `replay_valid == true`）；
4. **实机闭环校验（加分项）**：按求解器输出的动作序列，在摇篮里用 `exebox_runner.py` 实际走一遍（结束后按 `A` 撤回或直接退出不覆盖 1–183 号存档），核对最终实际剩余 HP / MP / 钥匙与求解器预测值是否 **100% 一致**。

---

## 四、交付物（打包为 `scarlet_cradle_handoff.zip` 回传）

仅打包 `cradle_out/` 目录：
1. `cradle_out/codex_extract.json`（图鉴抄录的官方怪物/特技/装备/技能文本）
2. `cradle_out/cradle_world.json`（摇篮可求解网格/图数据）
3. `cradle_out/cradle_observations.json`（对照实验样本）
4. `cradle_out/cradle_rules.py` & `cradle_out/cradle_plan.json`（本地拟合规则插件与求解结果）
5. `cradle_out/CRADLE_REPORT.md`（图鉴覆盖度、0 误差校验报告、实机重放对比结果、以及 1–183 号原存档 0 字节改动的 SHA-256 校验结论）
```
