# 《绯红编年史》独立辅助模块设计说明（`scarlet/`）

本目录与仓库主线的通用静态魔塔求解器（`mota/`）**完全隔离**，专门用于研究与开发针对《绯红编年史 ~ Chronicle of Scarlet ~》的实时外置辅助程序。

## 一、游戏文件与引擎调研结论

经对本地远程环境中的游戏安装目录（保存在仓库外部，绝不提交进 Git）进行文件头检查，确认技术栈如下：

| 项目 | 实测结果 |
| :--- | :--- |
| **引擎版本** | **Godot 4.2.1**（Windows x86_64，Vulkan 渲染，附带 `libgodotsteam.windows.template_release.x86_64.dll` 与 `steam_api64.dll`） |
| **资源打包方式** | 单可执行文件 `ChronicleOfScarlet.exe`（约 1.1 GB），尾部嵌入 Godot PCK v2（`GDPC` 魔数，约 1.02 GB） |
| **PCK 目录标志** | `flags = 0x1`（`PACK_DIR_ENCRYPTED`），表明内嵌资源目录处于加密保护状态 |
| **存档文件格式** | `motaSave*.save` / `autoSave*.save` / `ChapterSave*.save` 均以 `GDEC` 开头（Godot `FileAccess.open_encrypted` 加密） |
| **明文配置文件** | `Config.cfg`、`PlayerHandBook.cfg`（含 Equip/Skill/Item/Tutorial 图鉴 ID）、`PlayerMerit.cfg` 均为标准明文 Godot `ConfigFile` |
| **存档配套截图** | 每次手动存档均生成固定分辨率 **`1004 × 753` 无损 RGBA PNG**（`motaSave*.png`），在 `mapvaluedisplay=true` 下直接渲染精确的左侧 HUD 数值（`HP/MaxHP`、`MP/MaxMP`、血池、攻击、防御、护盾、速度、Q/W/E 技能消耗、4 种钥匙）及地图格上的精确战损/道具数值 |

### 合规与工程边界

1. **严禁提交商业游戏本体与玩家存档**：游戏文件与存档仅保存在远端开发机的仓库外部目录，绝不纳入 `MOTA_Solver` 的 Git 跟踪或推送至 GitHub。
2. **不破解/不绕过加密包或加密存档**：遵循合规与非侵入原则，不对加密的 Godot PCK 或 `GDEC` 存档执行密钥提取或解密操作。
3. **稳定、非侵入的实用数据通道**：
   - **明文配置读取（已实现 `scarlet/userdata.py`）**：直接解析 `Config.cfg` / `PlayerHandBook.cfg` / `PlayerMerit.cfg` 获取章节解锁与装备/技能/道具图鉴状态；
   - **无损存档 PNG 固定坐标读取（推荐替代实时视频 OCR）**：监听游戏存档目录中新写入的 `motaSave*.png`（固定 `1004 × 753` 像素精确渲染，无缩放、无压缩噪点），在固定像素 ROI 上做确定性字模匹配读取 HUD 数值与地图显伤，稳定性远高于通用屏幕截屏 OCR；
   - **交互面板手动同步**：配合 `scarlet/overlay.html` 随时修正状态或同步 `A` 键撤回。

## 二、模块结构（与 `mota/` 完全解耦）

```text
scarlet/
  mechanics.py   # 天赋树、装备构筑、Q/W/E 技能冷却、R 血池、F 血点、50步撤销栈与战损模型
  planner.py     # 区域视界束搜索 + Boss/精英最优技能组合推荐 + 攻防临界点雷达
  companion.py   # 本地 HTTP/JSON 实时辅助 Sidecar（端口 8766）与 CLI
  overlay.html   # 零依赖绯红主题交互式侧边辅助面板
tests/
  test_scarlet.py
```

## 三、快速运行

```bash
# 命令行查看示例战役的实时规划与 Boss 技能组合建议
python3 -B -m scarlet.companion

# 启动本地实时辅助服务与交互面板（浏览器访问 http://127.0.0.1:8766）
python3 -B -m scarlet.companion --serve --port 8766
```
