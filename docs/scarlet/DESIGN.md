# 《绯红编年史》独立辅助模块设计说明（`scarlet/`）

本目录与仓库主线的通用静态魔塔求解器（`mota/`）**完全隔离**，专门用于研究与开发针对《绯红编年史 ~ Chronicle of Scarlet ~》的实时外置辅助程序。

## 一、游戏文件与引擎调研结论

经对本地远程环境中的游戏安装目录（保存在仓库外部，绝不提交进 Git）进行文件头检查，确认技术栈如下：

| 项目 | 实测结果 |
| :--- | :--- |
| **引擎版本** | **Godot 4.2.1**（Windows x86_64，Vulkan 渲染，附带 `libgodotsteam.windows.template_release.x86_64.dll` 与 `steam_api64.dll`） |
| **资源打包方式** | 单可执行文件 `ChronicleOfScarlet.exe`（约 1.1 GB），尾部嵌入 Godot PCK v2（`GDPC` 魔数，约 1.02 GB） |
| **PCK 目录标志** | `flags = 0x1`（`PACK_DIR_ENCRYPTED`），表明内嵌资源目录处于加密保护状态 |

### 合规与工程边界

1. **严禁提交商业游戏本体**：游戏文件仅保存在远端开发机的仓库外部目录，绝不纳入 `MOTA_Solver` 的 Git 跟踪或推送至 GitHub。
2. **不破解/不绕过加密包**：遵循合规与非侵入原则，不对加密的 Godot PCK 执行密钥提取或脱壳操作。
3. **非侵入式外置辅助路线**：
   - **路线 A（存档状态同步）**：在用户本地 Windows 环境下读取 Godot 用户目录（`%APPDATA%\Godot\app_userdata\...`）中的明文/可解析存档快照（如可读），同步角色与当前战役进度；
   - **路线 B（屏幕感知 + 人工微调）**：通过本地窗口截屏 + HUD 数值 OCR / 地图模板识别向 `scarlet/companion.py` 的 `POST /api/scarlet/advise` 推送实时状态，并支持在 `overlay.html` 侧边面板上随时修正或同步 `A` 键撤回。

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
