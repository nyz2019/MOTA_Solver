# 《绯红编年史》(Chronicle of Scarlet) 全量关卡与图鉴数据库

本目录存放从《绯红编年史》游戏数据表（`Datatable/Dist/*.gd`）与全部地图场景（`Scene/Map/**/*.tscn.remap`）格式化提取的结构化 JSON 数据库，供 `scarlet/` 规则引擎、路线核验与全图求解器离线读取。本目录仅包含结构化数值与拓扑数据，不含任何二进制游戏资产或玩家个人存档。

## 一、目录结构

```text
datasets/scarlet/
  README.md                  # 本说明文档
  index.json                 # 全局索引（统计计数、图鉴条目数、全部关卡清单）
  codex/                     # 全量静态图鉴（8 类数据表 + 汇总）
    codex_summary.json       # 图鉴条目计数汇总
    enemies.json             # 全量怪物图鉴（842 条）
    skills.json              # 全量技能/特性图鉴（365 条）
    equips.json              # 全量装备/武器图鉴（185 条）
    talents.json             # 全量天赋树图鉴（88 条）
    items.json               # 全量道具/钥匙/能力之种图鉴（138 条）
    formulas.json            # 全量合成配方（174 条）与配方商店（19 条）
    shops.json               # 全量商店商品表（18 条）
    levels.json              # 角色等级成长与属性上限表（25 级）
  levels/                    # 全量 44 个战役（766 个房间，0 解析错误）
    challenge/               # 6 个挑战模式关卡（含 ChallengeSave 初始状态）
      C1_Relic.json          # 王女摇篮（葬神遗迹，43 房，214 经验怪，3 能力之种）
      C2_Temple.json         # 我心破碎（人类集会所，34 房，324 经验怪，9 能力之种）
      C3_AlchemistTower.json # 绯染灾变（炼金术师之塔，41 房，501 经验怪，32 能力之种）
      C4_Clocktower.json     # 铭刻过去之钟（幻象钟楼，36 房，408 经验怪，21 能力之种）
      C5_Trials5.json        # 禁忌的游戏（永冻天宫，22 房，195 经验怪，12 能力之种）
      C6_Juggernaut.json     # 赤红潜行者（主宰，40 房，584 经验怪，12 能力之种）
    main/                    # 21 个主线战役（M02_Tutorial .. M43_Bloodtower）
    side/                    # 16 个支线战役（M04_B01_AW .. M36_Black_and_White）
    hub/                     # 7 个主城/枢纽/结局/测试房间（M01_Template .. M44_ED）
```

## 二、关卡分类规则

关卡由 `Mission.gd` 中的 `missionType` 与 `Extra.gd` 中的挑战模式配置自动归类：

| 分类目录 | 判定条件 | 数量 | 说明 |
| --- | --- | ---: | --- |
| `levels/challenge/` | `Extra.gd` 中登记的挑战关卡 | 6 | 复用对应战役房间数据，并附带 `ChallengeSave/*.save` 固定初始状态、装备、天赋、技能与三大通关目标 |
| `levels/main/` | `missionType == 0` | 21 | 主线推进与试炼关卡（文件名 `M{mission_id:02d}_{mission_key}.json`） |
| `levels/side/` | `missionType == 1` | 16 | 支线探索、资源关与挑战原图（如 `M05_Relic.json`） |
| `levels/hub/` | `missionType < 0` 或 `name == "TestRoom"` | 7 | 主城、枢纽、模板、结局场景及测试房间 |

> 注：6 个挑战模式关卡对应战役复用原战役房间拓扑，但以 `schema_version: "scarlet.challenge_level.v1"` 单独封装，默认难度为灾厄模式（`difficulty: 1`）。场景中的小地图预览文件（`miniMap` 或 `*_Map` / `*Map` 后缀且非起点地图）已自动排除并记录在 `minimaps_excluded` 中。

## 三、JSON 数据格式与关键字段语义

### 1. 全局索引 (`index.json`)

- `schema_version`: `"scarlet.database.index.v1"`
- `counts`: 包含各分类关卡数、`total_missions`（44）、`total_rooms_parsed`（766）、`parse_errors`（0）
- `codex`: 各类图鉴条目数统计
- `levels`: 按 `challenge` / `main` / `side` / `hub` 分组的索引数组，每条含 `id`、`mission_id`、`map_name`、`start_map`、`room_count`、`exp_monsters`、`ability_seed_count` 与相对路径 `file`

### 2. 关卡文件 (`levels/**/*.json`)

普通关卡（`scarlet.level.v1`）与挑战关卡（`scarlet.challenge_level.v1`）共享 `summary` 与 `rooms` 结构；挑战关卡额外包含：
- `challenge_id` / `challenge_name` / `unlock_condition_mission`
- `victory_conditions`: 官方三大通关条件描述
- `initial_state`: 从 `ChallengeSave/*.save` 提取的初始状态，包含：
  - `start_map`、`start_pos`（`[x, y]` 格坐标）、`difficulty`（`1` = 灾厄难度）
  - 基础数值：`level`, `hp`, `max_hp`, `mp`, `max_mp`, `atk`, `def`, `mdef`（护盾）, `spd`, `blood_point`（血点）, `gold`, `exp`
  - 固定配装：`equip`（`weapon` + `jewery_1..4`）、`talents`（天赋 ID -> 名称与等级）、`skills`（初始地图技能）、`items`（初始背包道具）

每个房间 `rooms[room_id]` 包含以下核心字段：

| 字段 | 类型 | 语义 |
| --- | --- | --- |
| `room_id` / `map_name` | `str` | 内部房间键名（如 `Relic_00`）与游戏内显示名称（如 `遗迹 入口`） |
| `width` / `height` | `int` | 房间网格宽高（通常为 `25 × 15`，每格 `64px`） |
| `wall_cells` / `ice_cells` / `water_cells` | `list[[x, y]]` | 从 Godot 4 `TileMap`（`format=2`）解码的不可通行墙体、冰面、水域坐标集合 |
| `teleports` | `list[dict]` | 传送点事件：`pos`、`target_map`、`target_pos`、`target_dir`、`easy_only` |
| `monsters` | `list[dict]` | 怪物事件：`event`、`pos`、`enemy_id`、`name`、`hp`/`mp`/`atk`/`def`/`spd`/`exp`/`gold`、`skills`（技能名 -> 参数）、`raw_skills`（技能 ID -> 参数）、`phys_res`/`mag_res`/`skill_res`、`easy_only` |
| `items` | `list[dict]` | 道具事件：`pos`、`item_id`、`name`、`value`、`is_ability_seed`（`item_id` 在 `74..83` 为能力之种）、`easy_only` |
| `consumables` | `list[dict]` | 即拾消耗品/属性宝石：`pos`、`type_id`（`0=HP, 1=MP, 2=HPMAX, 3=MPMAX, 4=ATK, 5=DEF, 6=MDEF, 7=SPD, 8=ALL, 9=GOLD`）、`type`、`value`、`easy_only` |
| `doors` | `list[dict]` | 门与屏障事件：`pos`、`script`（`BarrierEvent.gd` / `RegionBarrierEvent.gd`）、`check_item_id`（`1=黄钥匙, 2=蓝钥匙, 3=红钥匙, 4=绿钥匙, 0=机关/变量门`）、`check_item_name`、`check_item_value`、`cost_item`、`easy_only` |
| `traps_gears` | `list[dict]` | 陷阱、机关与宝箱事件（`TrapEvent` / `GearEvent` / `ChestEvent` / `TreasureEvent`）及其原始属性 |
| `specials` | `list[dict]` | 含关键逻辑（权能、通关、Boss 切换、封印、商店、变量控制等）的脚本/组合事件摘要 |

> **`easy_only` 字段说明**：当事件包含 `ConditionEvent.gd` 且条件含 `gameDifficulty == 0` 时，`easy_only` 标记为 `true`；在灾厄难度（`difficulty == 1`，如挑战模式）下，该事件不会生效，且不计入 `summary.exp_monsters` 与 `summary.ability_seed_count`。

### 3. 图鉴文件 (`codex/*.json`)

所有图鉴文件均采用 `{ "schema_version": "...", "source": "...", "count": N, "entries": { "<id>": { ... } } }` 统一封装（`formulas.json` 同时包含 `formulas` 与 `formula_shops` 两个映射）：
- `enemies.json`：`enemyName`, `enemyMaxHp`, `enemyMaxMp`, `enemyAtk`, `enemyDef`, `enemySpd`, `enemyExp`, `enemyGold`, `enemySkill`（技能 ID -> 参数字符串）, 各类抗性
- `skills.json`：`skillName`, `skillNote`（含 `{0}` 参数占位符）, `skillType`, `skillCost`, `skillDamageType`（`0`=物理, `1`=魔法）
- `equips.json`：`equipName`, `equipNote`, `equipPrice`, `equipType`, `equipArr`（属性加成字典）
- `talents.json`：`talentName`, `talentNote`, `talentSkills`, `talentUnlockSkillNormal`, `talentUnlockSkillGreat`
- `items.json`：`itemName`, `itemNote`, `itemType`, `itemConsume`, `itemTemp`（其中 `1..4` 为黄/蓝/红/绿钥匙，`74..83` 为能力之种）
- `levels.json`：1–25 级升级所需经验 `expmax`、升级增量（`atkup`/`defup`/`mdefup`/`spdup`/`maxhpup`/`talentpointup`）及各属性基础上限（`atkmax`/`defmax`/`mdefmax`/`spdmax`/`maxhpmax`）

## 四、使用示例

```python
import json
from pathlib import Path

root = Path("datasets/scarlet")
index = json.loads((root / "index.json").read_text(encoding="utf-8"))
c1 = json.loads((root / "levels/challenge/C1_Relic.json").read_text(encoding="utf-8"))
levels = json.loads((root / "codex/levels.json").read_text(encoding="utf-8"))["entries"]

print(index["counts"])
print(c1["challenge_name"], c1["summary"]["room_count"], c1["summary"]["exp_monsters"])
```
