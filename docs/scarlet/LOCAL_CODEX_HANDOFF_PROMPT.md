# 交接给本地 Windows Codex 项目的完整启动提示词

> 将下方代码块内的全部内容直接复制并发送给本机 Windows 上的 Codex（放在仅包含《绯红编年史》游戏目录与存档目录的隔离项目中，Steam 处于离线模式）。

```markdown
# 任务目标：在本地 Windows（Steam 离线模式）自动化受控试探《绯红编年史》，输出可直接喂给求解器规则拟合引擎的结构化观测包

你现在位于一个仅包含《绯红编年史 ~ Chronicle of Scarlet ~》（`ChronicleOfScarlet.exe`）与用户存档目录的本地 Windows 项目中，Steam 已处于离线模式。
上游求解器项目（`MOTA_Solver/scarlet/`）已完成上下文门控、精确求解器与自动规则拟合器（`scarlet/rule_learner.py`），但因为远端 Linux 环境无法运行 Windows 游戏，需要你在本机通过**纯标准 Windows 窗口截图 + 官方键盘输入 + 受控撤回/读档**自动采集真实机制的“操作前/操作后”观测数据，打包输出 `transition_observations.json` 与少量关键说明，供上游全自动拟合出已验证的 `RuleSet`。

---

## 一、绝对红线（必须严格遵守）

1. **禁止破解与侵入**：禁止解密 `ChronicleOfScarlet.exe` 内嵌 PCK、禁止解密任何 `GDEC` `.save` 文件、禁止读写游戏进程内存或注入 DLL。
2. **禁止覆盖用户原有存档**：
   - 实验开始前先完整只读备份存档目录；
   - 单步试探**优先使用游戏官方自带的 `A` / `Backspace` 撤回键**（支持连撤 50 次关键操作：战斗、开门、释放技能），速度极快且零存档污染；
   - 若需要跨动作回档，仅允许使用**空闲的高编号测试槽（例如 195–199）**，严禁覆盖用户已有的 1–183 号手动槽及自动槽。
3. **禁止猜测**：任何未直接从游戏画面读清的字段填 `null`，并保留原始截图文件引用（`before_image_ref` / `after_image_ref`），严禁脑补公式。
4. **不打包版权资产**：最终回传的交付包只包含纯文本 JSON / CSV / Markdown 报告（不含游戏 EXE、DLL、PCK、加密 `.save` 或大批量原图）。

---

## 二、已确认的官方键位与基础环境信息

- 目标进程：`ChronicleOfScarlet.exe`（Godot 4.2.1，4:3 画面比例，如 `1004×753` / `996×747`）
- 官方按键（来自 Steam 商店说明）：
  - `↑ ↓ ← →`：移动角色 / 选择菜单选项
  - `Space`：确认文本 / 触发面前事件
  - `Q` / `W` / `E`：释放对应栏位的**地图技能**（注意：武器/装备/天赋在战役前固定，挑战模式无战中换装）
  - `A` / `Backspace`：撤回上一次关键操作（战斗、开门、放技能，最多 50 次）
  - `Z`：角色转身（测试方向性技能如 `E` 时非常有用）
  - `R`：使用血池回血；`F`：使用 1 点血点
  - `S` / `D`：打开存档 / 读档界面
  - `X` / `ESC`：打开菜单 / 返回上一级；`Tab`：切换光标/详情文本框；`G`：小地图
- 明文日志位置：存档目录下的 `logs/godot*.log`（可用于交叉确认 `Load/Save at n`、`卸载地图`、`参数对象:{mission_id}` 等事件）。

---

## 三、自动化执行步骤

### 第 1 步：只读窗口绑定与环境自检
1. 启动或附着已打开的 `ChronicleOfScarlet.exe` 窗口（按 PID 绑定 HWND，确认前台可见）；
2. 用标准 Windows 窗口截图 API（如 `mss` / `PIL.ImageGrab` / `PrintWindow`）截取当前画面并归一化为 4:3，验证左侧 HUD（HP/MaxHP、MP/MaxMP、血池、ATK/DEF/护盾/速度、三色钥匙、Q/W/E 徽标）可清晰读取；
3. 记录本机构建号与测试入口（优先选择**一个固定开局的挑战模式关卡**，例如《绯染灾变》或当前最易进入的挑战关，记录该关卡的**固定配装、固定天赋、Q/W/E 技能文本描述**——可通过按 `X` 打开菜单/技能详情页截图并 OCR 读取文字后按 `ESC` 退出）。

### 第 2 步：自动受控试探采集（P0 优先级，按以下顺序）
每做一个单变量实验，按固定循环执行：
`截操作前帧(before) → 发送按键执行动作 → 等待画面稳定 → 截操作后帧(after) → 按 A/Backspace 撤回（验证回到 before 状态）`

按优先级依次采集以下 5 类样本：
1. **E01–E03 普通战斗公式（至少采集 6–10 组不同怪物或不同属性样本，用于训练+留出验证）**：
   - 先用光标/怪物手册（查看怪物属性界面）读取目标敌人的精确 `hp`, `attack`, `defense`, `speed`, `traits`（怪物特殊技能文字）及地图上显示的战损叠字 `observed_overlay_raw`；
   - 记录战前/战后英雄的 `hp.current`, `second_bar.current`（MP 变化 = 战后回魔）, `aux_gauge.value`（血池变化）, `attack/defense/shield/speed`（effective）；
   - 尽量包含：**不同防御/护盾/速度的怪物**、能打穿与打不穿的对照、以及至少 1 组拿到宝石/属性变化后再打同一怪物的对照。
2. **E08 地图技能 `Q` / `W` / `E`（每个可用槽位至少采集 2–3 组）**：
   - 先从详情界面读取当前固定天赋下 `Q`、`W`、`E` 的官方文字说明；
   - 分别对着空地、相邻怪物、隔门/隔墙怪物（测 `W`）、直线怪物（配合 `Z` 转身测 `E` 推怪格数与伤害）施放，记录 MP 消耗、目标怪物 HP 变化、怪物位移格数、是否触发战后回魔，随后按 `A` 撤回。
3. **E04 门与三色钥匙 & E05 道具/宝石/药瓶**：
   - 记录拾取宝石/血瓶/钥匙前后的三层属性与资源变化（含是否受 `hp.max` 截断、是否溢出进血池）。
4. **E09 血池（`R` 键）与血点（`F` 键）**：
   - 受伤后按 `R` / `F` 记录 `hp.current` 与 `aux_gauge.value` 的精确变化。
5. **固定开局挑战模式快照**：
   - 导出该挑战模式开局的固定角色、装备、天赋、Q/W/E 技能描述与初始可见房间的对象清单（怪物位置+属性、门、钥匙、道具）。

---

## 四、输出数据契约（必须 100% 兼容上游 `scarlet/rule_learner.py`）

在输出目录 `handoff_out/` 下生成以下 3 个文件：

### 1. `handoff_out/transition_observations.json`
```json
{
  "schema_version": "1.0",
  "game_build": "21255699",
  "stage_name": "挑战模式名称（如 绯染灾变）",
  "fixed_loadout": {
    "character_id": "角色名",
    "weapon_name": "固定武器名",
    "equipment_names": ["装备1", "装备2"],
    "talent_names": ["天赋1", "天赋2"],
    "map_skills": [
      {"slot": "Q", "name": "技能名", "mp_cost": 2, "raw_description": "游戏内官方描述文本"},
      {"slot": "W", "name": "技能名", "mp_cost": 1, "raw_description": "游戏内官方描述文本"},
      {"slot": "E", "name": "技能名", "mp_cost": 2, "raw_description": "游戏内官方描述文本"}
    ]
  },
  "observations": [
    {
      "observation_id": "OBS-B001",
      "experiment_id": "E02",
      "evidence": "observed",
      "controlled": true,
      "action": {
        "kind": "battle",
        "target_ref": "怪物名称或坐标"
      },
      "enemy": {
        "name": "怪物名",
        "hp": 120,
        "attack": 35,
        "defense": 12,
        "speed": 10,
        "traits": ["先攻或其它游戏内原词"]
      },
      "observed_overlay_raw": "地图上显示的战损数字原文本，如 46 或 ???",
      "before": {
        "hp": {"current": 3200, "max": 3200},
        "second_bar": {"current": 12, "max": 12},
        "aux_gauge": {"value": 6192, "percent_display": 193.5},
        "attributes": {
          "attack": {"effective": 78, "base": null, "base_cap": null},
          "defense": {"effective": 58, "base": null, "base_cap": null},
          "shield": {"effective": 202, "base": null, "base_cap": null},
          "speed": {"effective": 12, "base": null, "base_cap": null}
        },
        "resources": {"key_a": 12, "key_b": 2, "key_c": 0, "flower_icon": 3}
      },
      "after": {
        "hp": {"current": 3154, "max": 3200},
        "second_bar": {"current": 12, "max": 12},
        "aux_gauge": {"value": 6192, "percent_display": 193.5},
        "attributes": {
          "attack": {"effective": 78, "base": null, "base_cap": null},
          "defense": {"effective": 58, "base": null, "base_cap": null},
          "shield": {"effective": 202, "base": null, "base_cap": null},
          "speed": {"effective": 12, "base": null, "base_cap": null}
        },
        "resources": {"key_a": 12, "key_b": 2, "key_c": 0, "flower_icon": 3}
      },
      "effect_notes": "可选：特殊现象记录（如战后回魔+1、怪物被推2格、隔门击杀等）",
      "target_hp_delta": null,
      "pushed_tiles": null,
      "unknown_fields": []
    }
  ]
}
```
> 地图技能样本中，`action.kind` 填 `"cast_map_skill"`，并增加 `"skill_slot": "Q" | "W" | "E"`，同时尽量填写 `target_hp_delta`（敌人掉血量）和 `pushed_tiles`（推怪格数）。

### 2. `handoff_out/stage_snapshot.json`
记录该挑战模式初始可见房间的网格/邻接关系、初始角色属性、固定配装/天赋、每个可见对象（怪物属性+技能、门颜色、钥匙、宝石、药瓶、特殊光环/小站）的坐标。

### 3. `handoff_out/COLLECTION_REPORT.md`
列出：采集总样本数、每项实验（E01–E09）的完成度与失败/阻塞项、OCR 人工抽检准确率、以及确认未改动任何原始存档槽的校验结果。

---

## 五、交付前自检
1. 确认 JSON 可被 `json.loads` 严格解析，所有数值字段为 `int`/`float`/`null`（非字符串）；
2. 确认所有 `battle` 样本均包含完整的 `enemy.hp/attack/defense/speed` 与 `before/after` 的 `hp.current` 和 `attributes.*.effective`；
3. 确认用户原有 1–183 号存档文件字节完全未被修改；
4. 仅将 `handoff_out/` 打包为 `scarlet_local_handoff.zip` 交给用户回传。
```
