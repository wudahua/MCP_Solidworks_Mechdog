# MCP_Solidworks_Mechdog 0.36.8

![version](https://img.shields.io/badge/version-0.36.8-blue) ![license](https://img.shields.io/badge/license-AGPL--3.0-green) ![platform](https://img.shields.io/badge/platform-Windows%20x64-lightgrey) ![python](https://img.shields.io/badge/python-3.9%2B-blue) ![SolidWorks](https://img.shields.io/badge/SolidWorks-2024%20%2F%202025%20%2F%202026-orange) ![MCP](https://img.shields.io/badge/MCP-stdio-purple)

当前正式版 **`v0.36.8`**（2027-01-02，补丁版：**修复两份 `v0.36.6` `dtv_complete` 全量验收反馈（`R2` `Belt3-27` 双曲线阵列实体下标稳定性 + `R1` 部分导出装配悬空引用防断链/自动裁剪 + `R3` 圆柱/圆锥配合 `axis_point` 透传对齐 `CrossCAD-IR` PR `#143`）**：C# `SelectSolidBodiesForPattern` 按特征树最早创建序号稳定排序 `solidBodies` 后再解析整数下标，`compiler.py` 显式区分 `int` 实体下标与 `str` 节点 ID，`TryReadCurvePattern` 在 `AccessSelections` 跳过/失败时暴露 `access_selections_ok=false` 与 `body_pattern`；`crosscad_package.py` 在 `allow_partial=False` 时拒出悬空引用装配、`allow_partial=True` 时自动裁剪缺失零件关联的 `component`/`mate`/`belt_chain` 并写入 `compatibility.json`（含 `l0_rebuildable=true`），确保整包通过 `verify_crosscad_package(..., check_dof=True)`；`ReadMates` 与 `_build_assembly_ir_from_recipe` 在 `GetClosestPointOn` 覆写面拾取点前保留原始 `axis_point` 并转换至组件局部坐标；公开工具 **85** / `search` 发现模式置顶 **5** 工具，15 个资源 + 2 个模板 + 1 个内置 Prompt，离线门禁 **80/80 PASS**，L0/L1 **58/58 PASS**，预编译执行层严格 10 文件白名单）。详见 [实机冒烟基线](docs/LIVE_SMOKE_BASELINE.md) · [GitHub Release](https://github.com/wudahua/MCP_Solidworks_Mechdog/releases/tag/v0.36.8)

> 让 AI 客户端通过 MCP，直接在 SolidWorks 里创建与逆向重建**原生可编辑的参数化特征树**——不是死网格，也不是脚本录屏模拟。

**MCP_Solidworks_Mechdog** 是由 **[机械狗社区](https://mechdog.cn/about.html)** 发起并开源的本地 MCP 服务（stdio）。本仓库分叉自已归档的上游项目 [eyfel/mcp-server-solidworks](https://github.com/eyfel/mcp-server-solidworks)（SolidPilot，基线 `17656272`），围绕真实工程中的**执行可信度、逆向重建、大装配配合与 Feature Graph IR** 持续深度维护。它通过本机 .NET 4.8 单 STA 执行服务（默认端口 `localhost:5001`）封装 SolidWorks 官方 COM API（当前 **85 个公开工具**，并支持 `MECHDOG_MCP_DISCOVERY=search` 节省约 94.9% 上下文 Token），让 **WorkBuddy、Claude Desktop、Cursor、Codex** 等 AI 客户端能够直接在本机 SolidWorks 中生成、读取、修改、比较并校验 `.SLDPRT` / `.SLDASM` 原生模型。

- **适合**：参数化零件与多级装配建模、已有 `.SLDPRT`/`.SLDASM` 逆向分析与高保真 IR 重建回环、2.5D STEP/哑实体半自动反特征识别、钣金与基础曲面建模、批量改尺寸出变体与自动化质量/惯性核验。
- **不适合**：纯手工艺术雕塑/A级汽车造型与 `Indent` 压凹、无本机 SolidWorks 与许可的纯云端建模、多客户端并发操作同一 SolidWorks 进程。

---

## 核心亮点

- **原生可编辑特征树 + 确定性 IR 编译器**：支持以 **Feature Graph IR**（`submit_feature_graph`）声明式提交完整建模图，由纯确定性 `pycompiler` 编译下推至 SolidWorks COM，编译期零二次 LLM 推理；支持 `sketch_mode="frozen"|"auto_dimension"|"fully_defined"` 输出带原生约束与尺寸的参数化草图。
- **全链路逆向与六项严格几何验证**：内置 `save_analysis → Feature Graph IR → rebuild_from_ir → compare_parts` 闭环，支持 `strict_extended` 六项门禁（拓扑、体积、面积、对角惯量、惯性积双口径、多实体体积）、`geometry_equivalent` 支撑面聚合与纯曲面 `PASS_SURFACE_ONLY`；配套 `cad-planner/step_reverse/` 实现 STEP 逆向 Gate D/E/F（原生树审计 + 改尺寸重建恢复 + 保存关闭重载）。
- **跨版本动态 Interop，免源码编译开箱即用**：内置 `SolidWorksInteropResolver`，启动时按安装目录 / 运行中进程 / COM 注册表动态解析本机 `SolidWorks.Interop.*` 程序集，预编译 Release ZIP 不打包任何 Interop DLL，一套二进制直接适配 **SolidWorks 2024 / 2025 / 2026**。
- **纯本地单 STA 可控与失败关闭**：所有几何计算均在本机 SolidWorks 进程内完成，不上传模型文件；内置 `state_version` 守卫、持久几何引用（`r8`/`r9`）、`execution` 端口隔离（`5001`）、原子落盘与有界修复（`run_bounded_repair`），证据不足或歧义时严格 fail-closed。

---

## 能力一览

| 场景类别 | 支持能力与代表工具 |
| --- | --- |
| **Feature Graph IR 与逆向回环** | 声明式零件/装配整图编译、断点续跑、分析工件生成与重建比较：`submit_feature_graph`、`save_analysis`、`validate_ir`、`attach_ir`、`rebuild_from_ir`、`compare_parts`、`compare_assemblies` |
| **STEP / 哑实体反特征识别** | 单趟 STA 面/环/边提取、2.5D 半自动反特征（多台阶/圆孔/横孔/非圆通槽与盲腔/多实体/闭合性门禁）、**`quiddity 0.7.3` Rust 识别器融合（回转体 `revolve` + 圆角/倒角锚点）**、FeatureWorks 原生薄适配：`analyze_model(loops/decompose_25d/quiddity/step_fuse)`、`recognize_features` |
| **草图与实体建模** | 2D/3D 参数化草图（直线/圆/三点弧/槽口/闭合样条/B-Spline 导出/跨基准面标注与 `FullyDefineSketch`）、拉伸/切除（含 `from_offset` / `region_anchors` / 薄壁 / 拔模）、旋转（多构造线自动轴回读）、扫描、放样、筋、异型孔向导（2D/3D）：`create_sketch`、`add_sketch_entities`、`add_dimension`、`extrude_feature`、`create_hole_wizard` |
| **修饰、阵列与多实体** | 常半径/圆锥/完整圆角（`FullRound`）、倒角、抽壳、线性/圆周/曲线阵列（特征与多实体）、镜像、分割、组合、移动/复制实体：`add_edge_feature`、`shell_feature`、`create_pattern`、`surface_finish_feature(operation="mirror_body"\|"split_body"\|"combine"\|"move_copy_body")` |
| **钣金与基础曲面** | 基体法兰、草图折弯、边线法兰、褶边（`hem`）、斜接法兰、闭合角、实体转钣金；曲面拉伸/旋转（含 `surface_revolve` IR）/放样/平面、缝合、加厚、修剪与镜像曲面：`sheet_metal_feature`、`surface_feature`、`surface_finish_feature` |
| **大装配与配合** | 多层嵌套子装配自底向上重建、批插组件（多语言默认配置别名）、零部件阵列、标准配合 + `width` / `gear` / `set` / `origin` / `@assembly` 几何锚点配合、原生 `Belt/Chain` 皮带链特征、`add_mates` 批建、世界坐标面/边读取与 `pose_relaxed` 校验：`insert_components`、`add_mate`、`add_mates`、`create_belt_chain`、`analyze_assembly` |
| **工程图、图纸分析与导出** | DXF/DWG 图纸分析（带 `UP/DOWN` 折弯标注钣金展开图直接构建）、工程图视图与标注、STEP/IGES/STL/PDF/DWG/DXF 批量导出：`analyze_drawing`、`export_document`、`batch_export` |

<details>
<summary>查看详细能力边界矩阵（v0.36.8 稳定基线，点击展开）</summary>

| 能力域 | `v0.36.8` 已验证覆盖（SW2024 SP4 / SW2025 SP5 / SW2026 SP0） | 明确边界 / `v1.0.0` 路线图 |
|---|---|---|
| **实体特征与 STEP 逆向** | 拉伸/切除（全 8 种终止条件 + 原生 `from_offset` + `region_anchors` + 薄壁）、旋转（`boss`/`cut` + 外部基准轴 + 多构造线自动轴回读）、扫描（含 **扭转扫描** `twist_ctrl`/`twist_angle`/`twist_turns`）/放样（对齐 `EXTSKETCHSEGMENT`/`Select4` 连接器防扭曲）、筋（含 `symmetric -> two_sided` 与 `is_norm_to_sketch` 规范化）、异型孔（2D/3D `point+axis`）、常半径/圆锥/完整/变半径圆角（`fillet_policy="verified"` 覆盖证明）、倒角、抽壳、阵列、镜像、分割、组合、移动/复制实体、**`step_to_sldprt` 工业级 L5 反特征识别**（`s01`–`s12` **12/12 100% `PASS_STRICT_EXTENDED`**，含法兰孔圆、45° 锪孔、六角盲腔、薄壁壳与多体回转件） | 复杂装配内修饰圆角/倒角局部无解析面时诚实降级保留核心原生树 |
| **参数化草图** | 2D/3D 草图（直线/圆/圆弧/3点弧/矩形/椭圆/样条/直槽/弧槽/点 + **B-Spline 控制点/阶数/节点向量精确写入** + **任意固定倾斜基准面 `sketch.ref.plane`**）；跨基准面 `add_dimension` / 原点锚定 `FullyDefineSketch`；多环草图重叠静态预检；`submit_feature_graph(sketch_mode="frozen"|"auto_dimension"|"fully_defined")` | — |
| **钣金特征** | 基体法兰（含开轮廓宽度/中面）、草图折弯、边线法兰（自定义多边轮廓与 gap/ReliefRatio）、褶边（`hem`）、斜接法兰（`miter_flange`）、闭合角（`closed_corner`）、实体转钣金（`convert_to_sheet_metal`） | 钣金薄壁切除、成形工具 |
| **装配体与配合** | 多层嵌套子装配递归分析与自底向上重建（内容哈希去重）、批插组件 `insert_components`、零部件阵列 `component_pattern`、标准配合 + `width` + `gear` + `screw` 螺距 + `set` / 单侧 `lock`（自动接地为 `fixed=true`）+ `origin` + `cylinder` 双阶段锚点（柱面点 + 严格唯一轴心点）、`@assembly` 几何锚点、原生 `Belt/Chain` 皮带链、`add_mates` 单次批建；**三方 `crosscad-package/1` 纯 Layer 1 装配包 `catia_block_pin_assembly` 5/5 `PASS_CORE_STRICT`** | `PathMate` 创建 |
| **高阶自由曲面（Stage S1–S5-C）** | `surface_extrude`（含 3D 草图拔模）、`surface_revolve`、`surface_loft`、`surface_planar`、`surface_offset`、`surface_extend`、`surface_fill`、`surface_boundary`（NetBlend 双向边界）、`surface_sweep`、`delete_face`、`surface_cut`（`side` 正反极性）、`split_line`、`move_face`、`var_fillet`、`knit_surface`（链式缝合）、`thicken`、`trim_surface`（`PostTrimSurface` 正反极性）、`mirror_body`、`hide_sketches_and_planes`；纯曲面 `PASS_SURFACE_ONLY` 与 `GetMassProperties2` 高精度模式 | PS5 手柄 282 片体收敛至 21 壳体（封存现场，规划后续版本）、`Indent` |
| **跨 CAD 互通与工程治理** | **`CrossCAD-IR v1.4.6`** **四核 $K_4$ 全连通（15/15 链）+ Phase 8 草图设计意图无损互通 + Phase 8.5 野生防漏门禁 + Phase 9 `package verify` / `dof-audit` ✅**（`Profile 1.4.0` 40 节点 `frozen` · L0–L2 **58/58** · `8Bar_Elevator` 13 件/19 草图/44 驱动尺寸 SW2024 实机 **13/13 `PASS_STRICT_EXTENDED`**、约束保留 `192/205`、驱动尺寸保留 `37/37`、`fd 5/19→5/19`、L4 改尺寸 PASS · L3 全仓 **`186`** 份证据 / **`178`** 条去重矩阵 / **`17`** 条有向链，SW 侧 25/25 `PASS_CORE_STRICT` + Phase 6 `freecad -> solidworks` 2/2 `PASS_CORE_STRICT` · L4 **`235/235`** 份已验真回执）；`profiles_supported: ["1.4", "1.3", "1.2", "1.1", "1.0"]`、`assembly_metrics` 全对齐、`creo-analysis/1` & `crosscad-package/1` 解包；**`.mechdog/` 统一目录 + `checkpoint v2` + 512 槽 `RUNNING`-safe 回执池**；**85 工具 / 15 资源 / 2 模板 / 1 Prompt / 79 离线门禁 / 24 项实机冒烟** | 单客户端串行 STA 执行（不支持多客户端并发操作同一 SolidWorks） |

</details>

---

## 3 步快速上手

### 1. 环境准备

| 项目 | 要求 |
| --- | --- |
| 操作系统 | Windows x64 |
| Python | 3.9+ x64（推荐独立 `.venv`） |
| CAD | 本机已安装并可正常运行的 **SolidWorks 2024 / 2025 / 2026** |
| .NET 运行时 | .NET Framework 4.8（Windows 10/11 默认自带；使用 Release 预编译 ZIP **无需安装 Visual Studio 2022**） |
| AI 客户端 | 支持 MCP stdio 的客户端（WorkBuddy / Claude Desktop / Cursor / Codex 等） |

> SolidWorks 软件与许可需自行取得；本项目按 GNU AGPL v3.0 开源，不随附任何 SolidWorks 商业 DLL。

### 2. 安装执行层与 Python 依赖

#### 方式 A（推荐，免 VS2022 编译）：使用自包含 Release ZIP 或一键升级脚本

1. 获取源码：
   ```powershell
   git clone https://github.com/wudahua/MCP_Solidworks_Mechdog.git
   cd MCP_Solidworks_Mechdog
   ```
2. 创建 Python 虚拟环境并安装依赖：
   ```powershell
   python -m venv .venv
   & .\.venv\Scripts\python.exe -m pip install -r .\requirements.txt
   ```
3. 从 [GitHub Releases](https://github.com/wudahua/MCP_Solidworks_Mechdog/releases) 下载对应版本的 `MCP_Solidworks_Mechdog-vX.Y.Z-win-x64.zip`，将压缩包根目录中的全部 10 个运行时文件直接解压到 `execution\solidworks\SolidworksExecution\bin\Release\`（若目录中存在旧版本残留的 `SolidWorks.Interop.*.dll`，请先删除）。
4. **后续一键安全升级（推荐）**：
   ```powershell
   powershell -ExecutionPolicy Bypass -File .\scripts\upgrade_mechdog.ps1
   ```
   脚本会自动停止旧执行层、拉取最新源码、下载对应 Release ZIP 与 `SHA256SUMS.txt`、强校验 SHA-256、清理残留 Interop DLL 并运行 `cad_doctor.py` 自检。

<details>
<summary>方式 B：从源码自行编译 C# 执行层（需 VS2022 Build Tools + NuGet CLI，点击展开）</summary>

```powershell
python -m venv .venv
& .\.venv\Scripts\python.exe -m pip install -r .\requirements.txt

# packages.config 必须先由 NuGet CLI 还原（仅 MSBuild -restore 不会还原 packages.config）
New-Item -ItemType Directory -Force .\.tools | Out-Null
Invoke-WebRequest https://dist.nuget.org/win-x86-commandline/latest/nuget.exe -OutFile .\.tools\nuget.exe
& .\.tools\nuget.exe restore .\execution\solidworks\SolidworksExecution.sln -PackagesDirectory .\execution\solidworks\packages

# 自动定位 VS2022 MSBuild（若 SW 不在默认路径，先设 $env:SOLIDWORKS_INSTALL_DIR）
$vswhere = "${env:ProgramFiles(x86)}\Microsoft Visual Studio\Installer\vswhere.exe"
$msbuild = & $vswhere -latest -products * -requires Microsoft.Component.MSBuild -find MSBuild\**\Bin\MSBuild.exe | Select-Object -First 1
if (-not $msbuild) { throw "MSBuild not found; install Visual Studio 2022 Build Tools." }
& $msbuild .\execution\solidworks\SolidworksExecution.sln /t:Build /p:Configuration=Release '-p:Platform=Any CPU'
```

</details>

### 3. 环境体检、一键注册与开始建模

```powershell
# 1. 只读 8 项环境体检（检查 venv、Release EXE、残留 Interop、5001 端口、SW 进程与 UAC 权限一致性）
.\.venv\Scripts\python.exe .\scripts\cad_doctor.py

# 2. 一键注册到 WorkBuddy / Cursor / Claude / Codex（自动备份 .bak-*，默认写入 search 5 工具模式；可改 -Discovery full）
.\scripts\register_mcp.ps1 -RunDoctor
```

<details>
<summary>手动配置 WorkBuddy / MCP 客户端 JSON（点击展开）</summary>

在 `~/.workbuddy/mcp.json` 的 `mcpServers` 中合并以下条目（不要覆盖其他服务）：

```json
{
  "mcpServers": {
    "MCP_Solidworks_Mechdog": {
      "command": "D:\\MCP_Solidworks_Mechdog\\MCP_Solidworks_Mechdog\\.venv\\Scripts\\python.exe",
      "args": [
        "D:\\MCP_Solidworks_Mechdog\\MCP_Solidworks_Mechdog\\adapters\\claude\\server.py"
      ],
      "cwd": "D:\\MCP_Solidworks_Mechdog\\MCP_Solidworks_Mechdog\\adapters\\claude",
      "env": {
        "PYTHONIOENCODING": "utf-8",
        "PYTHONUTF8": "1",
        "MECHDOG_MCP_DISCOVERY": "search",
        "EXECUTION_BASE_URL": "http://localhost:5001",
        "EXECUTION_EXE_PATH": "D:\\MCP_Solidworks_Mechdog\\MCP_Solidworks_Mechdog\\execution\\solidworks\\SolidworksExecution\\bin\\Release\\MCP_Solidworks_Mechdog.exe"
      }
    }
  }
}
```

修改配置后，在 WorkBuddy 连接器管理页点击「信任」并重连即可（注意：请保持 AI 客户端与 SolidWorks 的 Windows 权限一致，均普通权限或均管理员权限）。

</details>

连接成功后，直接用自然语言对 AI 说：

> **示例提示词**：「先确认 SolidWorks 就绪，用 Feature Graph IR 新建一个零件：100×60×10 mm 底板，上面居中加一个 40×30×15 mm 凸台，中心打一个 Ø12 mm 贯通孔，并在草图启用自动标注，完成后汇报体积和表面积。」

---

## CrossCAD 互通字段约定与跨 CAD 规范（`CrossCAD-IR v1.4.6`）

- **支持版本与认证状态**：锁定 `crosscad-ir @ git+https://github.com/wudahua/CrossCAD-IR@v1.4.6`（`Profile 1.4.0` 40 节点已正式 `frozen`，`RFC-002`/`RFC-003` 生效、`crosscad-edit-trial/1` 永久兼容 `/0`），支持 `crosscad-package/1` 官方 Schema + `package verify` + 零 CAD 6-DOF `dof-audit`，支持导入 `crosscad-ir/1.4`、`1.3`、`1.2`、`1.1`、`1.0`（`server_info.crosscad.profiles_supported: ["1.4", "1.3", "1.2", "1.1", "1.0"]`，默认导出 `1.2`）；在 `wudahua/CrossCAD-IR` 中全仓达成 **L0–L2 ✅（58/58）/ L3 ✅（全矩阵 186 份证据 / 178 条去重矩阵 / 17 链路，SW 侧 25/25 `PASS_CORE_STRICT`）/ L4 ✅（235/235 份已验真回执，`phase8_sketch_intent_8bar` SW `2/2 task_satisfied`）**。
- **Layer 0 → Layer 1 导出收紧（`adapters/claude/crosscad_export.py`）**：
  - 显式输出正交 `sketch.frame`；禁止向交换层写入拓扑下标（`edge_index`/`edge_indices`/`face_index`）及伪造零锚点（`FAKE_ZERO_ANCHOR`）。
  - `box` 省略 `ref` 时在 Layer 1 默认展开为 `front`（XY 平面、`+Z` 拉伸），Layer 0 原生 SW 保持历史 `top`（`+Y`）。
  - `surface_cut` 统一使用 `side ∈ {"positive", "negative"}`（SW 实机标定：`flip = (side == "positive")`）。
  - `var_fillet` 遵循选项 A（`edges` 必填，禁用 Layer 1 `radii`，`control_points` 与 `start_radius`+`end_radius` 严格互斥）；导入执行时自动按实际 Parasolid 边方向 `(x, y, z)` 字典序反转半径序，或对 3D `control_points[].point` 沿原生边 `start -> end` 投影排序。
  - `sweep` 轮廓草图允许引用任意前置草图（非邻接），与 `CrossCAD-IR` `ADJACENT_SKETCH_CONSUMERS` 严格对齐。
- **拉伸方向基准与扩展声明**：
  - `extrude_direction_basis` 支持 `"sketch_frame"`（新导出器统一推荐：恒沿 `n_f = xdir × ydir`）与 `"canonical_datum"`（历史兼容）。
  - `extensions_used` / `extensions_required` 识别 `solidworks` 命名空间；忽略外部非必需扩展时冒泡 `EXTENSION_IGNORED:<ns>` 图级告警。
- **跨端发包前必做清单**：
  1. 向 Creo / CATIA 发送 `.ir.json` 或 `crosscad-package/1` 前，**务必先运行 `crosscad-ir validate` 自检**（0 错误 0 缺口）；
  2. **严禁手改 `schema_version` 大小写**（必须保持精确小写 `"crosscad-ir/1.x"`）；
  3. 仅可从 [`PROVENANCE.md`](PROVENANCE.md) 标明的纯原创文件评估 MIT Clean-Room 复用，上游 SolidPilot 派生代码严格保持 AGPL-3.0。
- **拉伸/旋转精度与单位**：`save_analysis` 请求 `analyze_model` 的 `features` 与 `sketch` 时显式传 `precision=12`（默认 6 位会把非整微米深度如 `2.34375 mm = 0.00234375 m` 舍入成 `0.002344 m`）。`thin_ir_mapper` 保留 `depth`、`depth2`（米）、草图点/半径（米）、角度（弧度；下推到工具边界时 `math.degrees` 转度、不再二次舍入到 6 位）与阵列间距（米），基准面偏移/原点也不再 `round(..., 6)`。
- **方向 `reversed`（布尔值，始终显式输出）**：
  - 拉伸（凸台/切除）：`reversed` 相对草图的**规范法向**定义——`Front` 面 `+Z`、`Top` 面 `+Y`、`Right` 面 `+X`（非正交基准面取草图局部 `+Z` 并对齐规范正轴）。`reversed=false` 表示沿该规范法向挤出/去除（凸台与切除在特征分析与自动 IR 中均显式写出 `false` 或 `true`，不再省略 `false`）；`mid_plane` 对称拉伸几何上不受方向影响。
  - 旋转（凸台/切除）：`reversed` 为原生 `IRevolveFeatureData2.ReverseDirection`（即 `FeatureRevolve2` 的 `ReverseDir`），`false` 表示相对草图法向/旋转轴方向的默认正向旋转，`true` 为反向；特征分析与 IR 节点同样显式保留布尔值。
- **草图选区锚点 `region_anchors`**：
  - 向后兼容字段：`center`（三维模型坐标，米；旧版权重参考点，不保证在区域内）、`edge_count`、`perimeter`（米）。
  - 增量字段：坐标空间标记 `coordinate_space="sketch_local"`，`interior_point=[u,v]`（草图局部二维坐标，米，严格在外环内、所有孔外，`min_clearance` 米表示其到最近边界的距离），`interior_point_3d`（模型坐标米），`sketch_frame`（`origin` 米、`xdir/ydir/normal` 无量纲方向，均为模型空间向量，定义局部 `uv` 到模型坐标的映射），以及有序边界 `loops`（外环 `role="outer"` 在前、孔环 `role="hole"` 在后，含 `orientation`/`signed_area` 与按遍历顺序排列的 `edges`：`curve_id`、`u_min/u_max/start_param/end_param`（圆/弧参数为弧度）、`reversed`（`true` 表示沿源曲线参数递减方向遍历，`start_uv/end_uv` 始终以遍历顺序给出，坐标米）），并记录 `selection_index`（选区顺序）、`region_index`、`sketch_feature` 与 `owner_feature`。
  - 重选与失败语义：`SelectSketchRegions` 优先按 `sketch_local` 内部点包含关系匹配区域，不依赖 SW `GetSketchRegions()` 枚举序号，也不受锚点携带的旧 `center`/`region_index` 干扰；旧格式（仅 `center`）锚点继续按原逻辑匹配。导出或重选无法稳定求出唯一锚点时，明确返回/标记 `anchor_unresolved`（附原因），整组 `region_anchors` 失败关闭，绝不静默丢弃部分锚点或退回整张草图。

## 架构与离线验证

```text
WorkBuddy / Claude / Cursor / Codex (MCP stdio)
  → Python MCP Adapter (adapters/claude/server.py · 85 tools / search 5 tools)
  → Feature Graph IR + deterministic pycompiler (零二次 LLM 推理)
  → C# .NET 4.8 REST Execution Service (localhost:5001)
  → Single STA Thread → SolidWorks COM (动态 Interop 解析)
```

只有 C# 执行层接触 SolidWorks COM；离线回归命令（已接入 `.github/workflows/ci.yml` 自动运行）：

```powershell
# 一键全量离线门禁（57/57 PASS，含 AST 未定义全局名扫描与工作树零污染校验）
& .\.venv\Scripts\python.exe .\scripts\crosscad_offline_gate.py

# 全部适配器单元与契约测试（630+ 项）
& .\.venv\Scripts\python.exe -m unittest discover -s .\adapters\claude\tests -p "test_*.py"

# 85 工具 / 15 资源 / 2 模板 / 1 Prompt / VERSION 同步门禁
& .\.venv\Scripts\python.exe .\adapters\claude\tests\test_schema_contract.py
```

> 离线测试通过不代表 SolidWorks COM 行为已验证；真实几何与配合回归需在目标 SolidWorks 版本上运行 `scripts/live_smoke_suite.py`（24 项实机冒烟基线见 [docs/LIVE_SMOKE_BASELINE.md](docs/LIVE_SMOKE_BASELINE.md)）。

---

## 关于我们 · 机械狗社区

本项目由 **[机械狗社区](https://mechdog.cn/about.html)** 发起人 **David（[@wudahua](https://github.com/wudahua)）** 发起维护。

**机械狗社区** 是一个专注于机械领域的互联网社群，通过分享「AI + 机械」工具与实践、设计图纸、技术文档、机械视频、招聘信息与采购/设计需求，已汇聚 **40 万+** 机械行业从业者。

### 社区平台矩阵（扫码入口见 [mechdog.cn/about.html](https://mechdog.cn/about.html)）

| 平台 | 名称 | 主要内容 |
| --- | --- | --- |
| **官网** | [机械狗社区（mechdog.cn）](https://mechdog.cn/) | 社区导航、AI+机械专题与官方扫码入口 |
| **微信公众号** | `机械图纸狗` / `机械视频狗` | 每日免费分享机械设计图纸、精选机械视频 |
| **微信小程序** | `极客共享` | 机械图纸搜索下载、视频学习、机械知识库 |
| **视频号 / 抖音 / B 站** | `机械狗社区` | 机械设计图纸与 AI+CAD 实战演示视频 |
| **微信交流群** | 社区微信群 | 每日图纸/视频分享与 AI 建模交流答疑 |
| **知识星球** | `机械狗 VIP 社区` | 机械加工、设备采购、委托设计等需求对接与深度资源 |

### 机械狗社区「AI + 机械」开源矩阵

| 方向 | 项目仓库 | 简介 |
| --- | --- | --- |
| **Creo 建模** | [MCP_CREO_MechDog](https://github.com/wudahua/MCP_CREO_MechDog) | 一句话生成可编辑原生特征树（草图/实体/钣金/装配/工程图/曲面），官方 Toolkit 驱动 |
| **SOLIDWORKS 建模** | [MCP_Solidworks_Mechdog](https://github.com/wudahua/MCP_Solidworks_Mechdog)（本项目） | 逆向重建与三维建模：特征级 IR、确定性编译、STEP 反特征、装配与回环验证 |
| **SOLIDWORKS 仿真** | [Solidworks_ClashMate_MechDog](https://github.com/wudahua/Solidworks_ClashMate_MechDog) | 本机自动运行 Motion Analysis 运动仿真与姿态核验 |
| **SOLIDWORKS 工程图** | [Solidworks_AssetMate_MechDog](https://github.com/wudahua/Solidworks_AssetMate_MechDog) | 一条命令出工程图，覆盖出图、标注、自检与原生 BOM 明细表 |
| **CATIA V5 建模** | [MCP_CATIA_MechDog](https://github.com/wudahua/MCP_CATIA_MechDog) | 一句话生成可编辑原生特征树，COM Automation 驱动 |

---

## 近期版本演进

- **`v0.36.8`（2027-01-02）**：**两份 `v0.36.6` `dtv_complete` 全量验收反馈（R1/R2/R3）根治补丁版**——① **`R2` `Belt3-27` 双曲线阵列实体下标稳定性（`SolidWorksService.Features.cs` / `compiler.py` / `SolidWorksService.Analyze.cs`）**：`SelectSolidBodiesForPattern` 在解析整数实体下标前按特征树最早所属特征序号稳定排序 `solidBodies`，规避 SolidWorks `GetBodies2` 在多次倒角后重排链表导致的错选主环体膨胀（`34,218` 面 / `20.8 MB`）；同时补充基于所属特征名的唯一实体匹配与 `ExecLog` 审计日志；`compiler.py` `_plan_node`（`curve_pattern`）显式区分 `int` 实体下标与 `str` 节点 ID；`TryReadCurvePattern` 在 `AccessSelections` 跳过/失败时输出 `access_selections_ok=false` 并只读回显 `body_pattern`；SW2024 SP4 实机重放旧手工图（`bodies:[1]`）与新鲜自动 IR（`bodies:["n11"]`）双双恢复 **`PASS_STRICT_EXTENDED`、`58-1626-4224-2816 EXACT`、`dV=0.0000%`（`1.15 MB`）**；② **`R1` 跨机包悬空组件引用防断链与自动裁剪（`crosscad_package.py`）**：`allow_partial=False` 时拒出含悬空引用的装配（`SKIPPED_INVALID` / `PACKAGE_COMPONENT_REF_BROKEN`）；`allow_partial=True` 时自动裁剪指向缺失/跳过零件的 `component` 节点及关联 `mate`（兼容 `sides` 与 `a`/`b`）/ `belt_chain` 节点，若装配变空则 `EMPTY_ASSEMBLY_AFTER_PRUNE`，并在 `compatibility.json` 显式标注被跳零件 `l0_rebuildable=true` / `skip_reason="profile_gap"` 及 `pruned_components` / `pruned_mates`（经 `crosscad_ir.verify_package(profile="1.4", check_dof=True)` 实测零错误且 `dof_audit` 非空）；③ **`R3` 圆柱/圆锥配合 `axis_point` 透传对齐 `CrossCAD-IR` PR `#143`（`SolidWorksService.Assembly.cs` / `server.py`）**：`ReadMates` 在 `GetClosestPointOn` 覆写面拾取点前将原始 `EntityParams[0..2]` 保留为 `axis_point`，`_build_assembly_ir_from_recipe` 反变换至组件局部坐标写入 `anchor.axis_point`；SW2024 SP4 实机圆柱同心配合回读验证 `axis_point=[0.05,0,0.04]`、`near=[0.04,0,0.02]`（径向偏差精确等于半径 `r=0.01`），局部坐标 `[0,0,0.04]`；④ 新增回归测试并登记为门禁第 **80** 步 `v0368_belt3_dangling_pkg_and_axis_point`（离线门禁 **`80/80 PASS`**、L0/L1 **`58/58 PASS`**）。
- **`v0.36.7`（2027-01-02）**：**三份 `v0.36.6` 实测反馈 P0/P1 全清零补丁版**——① **装配防漂移、姿态恢复与只读诊断（`SW-M1/M2/M3`）**：`_build_assembly_ir_from_recipe` 对 `coincident`/`concentric` 默认输出 `alignment="closest"` 防止回灌翻向（保留 `distance`/`angle`），同步 `recipe://usage/mapping_assembly`；`_compute_assembly_pose_check` 返回 `mismatch_count` 与最多 20 项失配明细，`submit_feature_graph` 失配时追加 `WARNING=POSE_CHECK_MISMATCH`；`set_component_transform` / `set_component_fixed` 新增 `rebuild=false` 与 `transforms_json` / `components_json` 批量参数，回读失配细分 `POSE_REVERTED_BY_SOLVER`（返回 `requested`/`readback`/`position_err_m`/`rotation_err`/`was_floating`）；`analyze_assembly` 新增 `features`（读取装配特征树与 `IBeltChainFeatureData`）并为 `mates` 补充 `raw_alignment`/`flipped`/`suppressed`/`error_code`/`mate_group`；② **`keep_features` Layer 1 整包导出与 CLI fail-closed（报告 2）**：`crosscad_export.py` 将 `fillet`/`chamfer` `keep_features` 迁入 `extensions.solidworks` 并清理自动 IR 根级内部元数据；`crosscad_package.py` 支持直接脚本运行（双兼容导入）、全跳过时返回 `EMPTY_EXPORT` 不写非法 `manifest.json`/`hashes.json` 并同步 `SKIPPED_INVALID` 错误至顶层 `gaps[]`、CLI `--verify` 透传 `--profile`、缺失 `crosscad_ir` 时严格 fail-closed 报 `CROSSCAD_IR_MISSING`；③ **`CreatePattern` 零实例 fail-closed（报告 3）**：创建前后比对 `BuildBodySummary`，几何零变化立即回滚删除空壳特征并返回 `PATTERN_NO_INSTANCES`（引导分离多实体改用 `bodies_json`）；④ 新增门禁第 **79** 步 `v0367_feedback_fixes`（离线门禁 **`79/79 PASS`**、L0/L1 **`58/58 PASS`**）。
- **`v0.36.6`（2027-01-02）**：**升锁 `CrossCAD-IR @v1.4.6` + 官方 `crosscad-package/1` Schema 对齐 + `package verify` / `dof-audit` 门禁 #78 补丁版**——① **`4ebe828`**：`requirements.txt` 升锁 `crosscad-ir@v1.4.6`；`adapters/claude/crosscad_package.py` 严格对齐 `schema/crosscad-package.schema.json`（`additionalProperties: false`），顶层按单件/装配输出 `kind` / `ir_file`（或 `entry`）/ `baseline_file` / `node_count` / `component_count` / `mate_count` / `compatibility_file` / `gaps[]`，将 `generator` / `build_order` / `part_key` / `asm_key` / `source_name` 迁入先落盘的 `compatibility.json` 并强同步顶层 `gaps[]`；`compiler.py` `_load_manifest_key_map` 同时兼容 `path` 与 `ir_path` 并在省略 key 时从文件名推导；② `verify_crosscad_package()` 及 CLI `--verify` 正式接入 `crosscad_ir.verify_package(..., strict_export, strict_intent, strict_fields, check_dof)`，新增回归测试 `test_v0366_v146_package_verify_and_dof_audit.py`（单件/2 件装配 `dof-audit` `system_dof=1, spin=1, mech=0`/partial 缺口同步/负例全绿）并登记为离线门禁第 **78** 步；③ 完成 `CrossCAD-IR` Issue #138 **`RFC-004` Stage 1 会签回执**；④ C# 执行层功能与 `v0.36.5`（SW2024 SP4 `24/24` 冒烟 + `candela`/`Belt1/3/4` `PASS_STRICT_EXTENDED`）一致并重编内嵌 `ProductVersion=0.36.6`；离线门禁 **`78/78 PASS`**、L0/L1 **`58/58 PASS`**。
- **`v0.36.5`（2027-01-02）**：**`analyze_model` 严格 JSON 兼容修复 + `candela`/`Belt1–4`/`P6` 实测回归清零补丁版**——① **报告 1（严格 JSON 契约）**：修复 `cad-planner/step_reverse/verifier.py`（`_parse_mass_volume` 优先解析 `data.volume` 信封并兼容旧 `volume=` 文本）与 `scripts/live_smoke_suite.py`（`T1`/`T17–T22` 恢复解析），同步 `analyze_model` docstring 与 `tool-schemas.json`（含 `feature_map` `partial`/`next_offset`）；SW2024 SP4 官方冒烟恢复 **24/24 PASS**（`T15 step_to_sldprt` **`L5` / `PASS_STRICT_EXTENDED` / `dV=0.0000%`**）；② **报告 2（`M1`/`M2`/`M3`/`M5`/`M6`）**：`M1` C# `Analyze.cs` 与 `thin_ir_mapper.py` 始终显式输出 bool `draft_outward`（`candela` `tighten("1.4")` `ok=True`、`PASS_STRICT_EXTENDED`）；`M2` 新增 `CurvePattern` 自动 IR（含 `BeltProfileFeature`、特征级与实体级 `body_names -> bodies`、`compiler.py`/`lowering.py` IR ID→runtime body 名翻译、等距省略 `1e-8` 占位 `spacing`），多实体回滚守卫调整为 `sheetBodies >= 25 || totalBodies >= 100`，并新增 `PrincipalAxisStrict`（`near1=0.999999, near0=1e-4`）与 `IFace2.GetClosestPointOn` `face_anchor` + `_sketch_node` 法向复核（防止 `0.3°` 微倾平面塌缩为 `Top Plane`）；`M3`（`P6`）`ReadMates` 对落于本地原点的配合平面做 8 点内部探测（`face_closest_point_off_origin`）并标记圆/圆柱/圆锥 `origin_geom_verified=true`，`_build_assembly_ir_from_recipe` 聚合连续 `derived_from="belt"` 为 `belt_chain`（`dtv_complete` `[2,2,6,6]`）并归类 `lock_to_sketch` 为 `unsupported_mate_type`；`M5` 加固 `TryIsSmoothTangentSeam`（NaN/Inf、`IGetSurface()==null`、COM 释放保护）；`M6` 非扭转 `sweep` 返回空时追加 `[SWEEP_PROFILE_OFF_PATH]` 诊断；③ 离线门禁 **`77/77 PASS`**、L0/L1 **`58/58 PASS`**。
- **`v0.36.4`（2027-01-01）**：**`CrossCAD-IR @v1.4.5` 全地形履带滑板车实测 `P1–P7` 全清零 + `fillet` 180° G1 光滑接缝过滤与 `propagate_tangent` 同链消重补丁版**——① **升锁 `crosscad-ir@v1.4.5`**：对齐 `sweep`/`surface_sweep` 扭转阈值 `1e-12` 与 `orientation` 护栏、`curve_pattern` 4 键（补齐 `align_to_curve`）、`revolve.revolve_type="blind"` 无害默认清理、`extrude.thin_thickness2` 放行交由 `@v1.4.5` 校验及 `origin_anchor_verified=true` 单位 `dir` 强校验；② **滑板车实测 `P1–P7` 修复**：`P1` 恢复 `AddToDB=true` + 关闭自动推断 + `sgMERGEPOINTS` 端点合并并提高 `CreateArc` 圆心预吸附阈值 `1e-12→1e-8`（`Belt1/2/3/4` 4/4 `EXACT`）；`P2` 对 `auto_generated=true` 非零偏移翻转基准面同步转换 `reversed`（`blocchetto_anteriore`/`cylinder`/`piston`）；`P3` `TryReadSweep` 读回扭转角与方向并 Fail-Closed（`spring`）；`P4` 模式字段卫生与 `geometry_pattern` 迁入 `extensions.solidworks`；`P6` `save_analysis(assembly)` 自动生成 `ir.graph`、`IFace2.GetClosestPointOn` 真实面锚点、`crosscad_package.py` 将 `belt_chain`/`derived_from="belt"` 等 `omitted_mates` 显式写入 `compatibility.json` 与 `manifest.json` `gaps[]`；`P7` `TryReadRefAxis` + 自动解析中文命名基准轴（`puleggia`）；③ **`fillet` 180° G1 光滑接缝过滤与同链消重（Issue #124 #25）**：C# `TryReadFillet` 新增 `TryIsSmoothTangentSeam`（法向点积 `>= 0.9994`）与 `TryGetEdgeEndpointTangents` 端点切向 Union-Find 消重（输出 `filtered_smooth_seam_count`/`deduped_tangent_chain_count`），Python `tighten_ir_to_profile` 新增 `_clean_fillet_edges_for_export`（同步支持 `smooth_seam`/`dihedral_deg>=178` 过滤、近重合去重与解析切向链去重）；④ 离线门禁 **`76/76 PASS`**、L0/L1 **`58/58 PASS`**。
- **`v0.36.3`（2027-01-01）**：**`CrossCAD-IR @v1.4.4` Phase 8.5 野生防漏门禁与多轮廓拆解 + 真实草图意图沙箱回滚 + 严格 `knit` 裁剪边预检 + `SW-1/2/3/5` 补丁版**——① **`1bcf751`（Phase 8.5 `[TO:SW]`）**：升锁 `crosscad-ir@v1.4.4`；`crosscad_export.tighten_ir_to_profile("1.4")` 启用满配 `verify_export(..., strict_intent=True, strict_fields=True)`、扩展禁用拓扑/Layer-0 键（`region_index`/`region_indices`/`loop_index`/`contour_index`/`segment_index`/`segment_id`/`edge_id` 及 `region_anchors` 内 `loops`/`owner_feature`/`curve_id`/`skseg:*`）、清理已知 SW Layer-0 元数据并 Fail-Closed 拦截未知厂商字段与未标定 `flip_side_to_cut`/`draft_angle`、新增可确定多轮廓共享草图自动拆解；`crosscad_package.py` 补齐顶层扁平 SI 基线、`tight_bbox_m`、`manifest.json` `path`/LF `sha256`/`baseline_sha256` 及 `allow_partial` 缺口入账；修复 **`SW-1`**（`analyze_model` 严格 JSON）、**`SW-2`**（advisory `handled=true` 去重聚合）、**`SW-3`**（反向面法向 `INFO:` + `extrude_direction_basis='sketch_frame'` 提示）、**`SW-5`**（装配 `component_name_map` + `pose_check`）；② **`ff0ce03`**：修复 `ApplySketchIntentSandboxed` 真实 3D 坐标/系统值/多重集关系指纹回滚（SW2024 实机 5/5 PASS，`0.0 m` 漂移）、EXE 内嵌 `VERSION`、单一事实来源 `RECIPE_VERSION`、`search` 模式 `mechdog_call_tool` 路标与 `extra="forbid"`；③ **`3bd51f2`**：严格显式公差 `knit` 自由边预检改用裁剪边 `IEdge.GetCurveParams3()` + `IEdge.GetClosestPointOn()`（SW2024 实机 3/3 PASS）；④ 离线门禁 **`75/75 PASS`**、L0 **`58/58 PASS`**。
- **`v0.36.2`（2027-01-01）**：**内置 `acceptance_sop` 逆向验收规范与 `reverse_engineer_sop` MCP Prompt 补丁版**——① **`589bd98`**：在 `cad-planner/recipe-usage.md` 新增单一数据源章节 `## acceptance_sop`，暴露为 `recipe://usage/acceptance_sop`、`get_recipe(section="acceptance_sop")` 与 `@mcp.prompt("reverse_engineer_sop")`，并在 `save_analysis`、`rebuild_from_ir`、`get_recipe` 及 `recipe://usage/index` 添加路标提示；固化零默认豁免、`default`/`strict` 两档锁定、大装配 `<= 20` 独立零件全量 / `> 20` 必抽检 10 个关键件 + 关键驱动配合、`final_reload` 持久化重载与强绑 `CrossCAD-IR` Layer 1 导出；同步 `CONTRACT_FREEZE_v1.0.md`、`README.md` 与 `tool-schemas.json`，在 `test_schema_contract.py` 新增 `find_prompt_drift()` / `test_prompt_surface_in_sync()` 与路标检查；② C# 执行层零改动，沿用 `v0.36.1` 经 SW2024 实机验证的 10 文件运行时白名单二进制；③ 离线门禁 **`73/73 PASS`**、L1 **`58/58 PASS`**。
- **`v0.36.1`（2027-01-01）**：**`trim_surface` 互裁 `pick_points` 保真、草图 `eid`/IR 契约对齐与装配体世界空间真紧致包围盒补丁版**——① **`e92daa8`**：修复 `SolidWorksService.Surface.cs` 互裁 `PreTrimSurface(mutual=true)` 忽略临时片体选点侧与单选点 `keep` 静默丢弃片体缺陷（新增参与片体 `0.0015 m` 覆盖率 fail-closed 守卫、`unpickedPiecePts` 后置核验与自动回滚回退至加固 `SplitLine + DeleteFace + Knit`，SW2024 SP4 实机 **`12/12 PASS`**）；`ReadSketch` 并列输出 1-based `eid`（`e1..eN`）；同步 `add_sketch_constraint`/`analyze_model`/`rebuild_from_ir` 文档与 `tool-schemas.json`；补齐 `feature-graph.schema.json` 中 5 个缺失 `NODE_TYPES`（`cosmetic_thread`、`draft`、`scale`、`IR:split_body`、`untrim_surface`）及 `test_ir_schema_contract.py` 双向严格相等门禁；对齐 `CONTRACT_FREEZE_v1.0.md`、`OPERATIONS_HANDBOOK.md`、`README.md` 版本与 `export_default: "1.2"` 口径，注册第 73 步离线门禁；② **`66b3518`**：`_save_assembly_analysis()` 自动读取 `analyze_assembly("geometry", bbox_mode="tight", precision=9)` 记录世界空间真紧致包围盒（`crosscad_package.extract_baseline_from_artifact` 识别 `solidworks_GetExtremePoint_world_tight`），并配合 `CrossCAD-IR` 校准 `sw_8bar_elevator_assembly_v14/baseline.json` 真紧致包围盒（`min_x: -0.197989792 → -0.196674676 m`，与 FreeCAD 独立 OCCT `0.0 m` 吻合，重建 `bbox_abs_m = 1.0e-9 m`）；③ 离线门禁 **`73/73 PASS`**、L1 **`58/58 PASS`**。
- **`v0.36.0`（2027-01-01）**：**Phase 8 Step 8.2 草图几何约束与驱动尺寸无损互通 + 升锁 `crosscad-ir@v1.4.3` 里程碑版**——接入满配 `verify_export(profile="1.4", source_summary=..., strict_intent=True)`、2D 草图 `eid`/`hybrid`/`@origin`/`intent_summary` 逆向提取（零伪造 `fix`、单列 `dropped_unsupported_anchors`）、冻结 `1e-6 m` 单条回滚沙箱（`apply_sketch_intent` + `design_intent_metrics`）及微间隙预警 `SKETCH_MICRO_GAP_OR_SHORT_SEGMENT`；SW2024 SP4 `8Bar_Elevator` 13 件/19 草图/44 驱动尺寸实机验收 **`13/13 PASS_STRICT_EXTENDED`**、约束保留 `192/205`、驱动尺寸保留 `37/37`；交付 `CrossCAD-IR` PR #127（`sw_8bar_elevator_assembly_v14` 基准包 + L3 总成 `PASS_CORE_STRICT` + L4 `2/2 task_satisfied`）；离线门禁 `72/72 PASS`。
- **`v0.35.4`（2026-12-31）**：**升锁 `CrossCAD-IR v1.4.2`（四核 $K_4$ 全连通）+ 曲面 P0/P1 安全护栏与开放片体度量 + SW2026 混合树 `downstream_ir_draft` 修复补丁版**——① **`b1bc2c8`**：`thin_ir_mapper._IGNORED_TYPES` 补齐 7 类 SW2026 系统文件夹与 `_is_ignored_feature_type()` 保守 `*BodyFolder`/`*FtrFolder` 后缀，`validation/engine.py` 同步更新，`_build_hybrid_failure_enrichment` 显式上报 `downstream_ir_draft_error`（严禁静默吞异常），保持混合树 fail-closed 主判定，并对齐 `docs/CONTRACT_FREEZE_v1.0.md`；② **`e854332`（曲面 v2.0 P0）**：`SolidWorksService.Surface.cs` 解耦放样 G1/G2（拒绝 G2/curvature/default 静默降级）并禁止边界曲面连续性异常或失败时静默回退 `InsertLoftRefSurface2`，`SolidWorksService.Features.cs` 实体 `loft` 同步拦截 G1/G2；`ir_schema.py` / `crosscad_export.py` / `thin_ir_mapper.py` 强制 `thicken.side` 显式输出与 `surface_offset.reversed` 规范布尔键并拦截未标定连续性；③ **`70862f4`（曲面 v2.0 P1）**：`SolidWorksService.Analyze.cs` 新增纯开放片体 `ComputeOpenSheetMetrics`（`output_kind=open_sheet`、`area_centroid`、`free_edge_count`、`boundary_loops`、`connected_components`、`normal_dir`、`normal_stations`）；`SolidWorksService.Surface.cs` 为显式紧容差 `knit` 新增**调用前自由边距离预检**（规避 SW2024 `InsertSewRefSurface` 内部最小容差偷合 `0.02 mm` 缝隙），实机验证 `P0`/`S01`/`S02 ±5mm`/`S03`/`S06`（`0`/`0.005`/`0.02 mm`）全绿；打通 `server.py` / `evaluate_crosscad_rebuild.py` / `crosscad_evidence.py` 开放片体评估链路；④ 升锁 `crosscad-ir@v1.4.2`（四核 $K_4$ 15/15 链全连通 + PR #110 护栏），新增门禁第 69 步 `surface_p0_p1_guards_v0354`（离线门禁 **69/69 PASS**、L1 **58/58 PASS**），Release EXE `1,039,360` 字节（SHA-256 `20461f0ad1e038eb481c23b3a3c6f833e206b277b6e625b713f422f11fde6316`）。
- **`v0.35.3`（2026-12-31）**：**升锁 `CrossCAD-IR v1.4.1`（FreeCAD 第 4 CAD 枚举）与 Phase 6 `freecad -> solidworks` L3/L4 实机全绿闭环补丁版**——① `requirements.txt` 与 `test_v0351_basebody_reverse_and_guards.py` 升锁至 `crosscad-ir@v1.4.1`（合入 FreeCAD 第 4 CAD 枚举与 schema 支持，提交 `863a636`），离线门禁 **68/68 PASS**（含单进程全量 `pytest`）与 L1 **58/58 PASS**；② SolidWorks 32.4.0 实机完成 `CrossCAD-IR` Phase 6（Issue #107 / [PR #108](https://github.com/wudahua/CrossCAD-IR/pull/108)，3/3 远端 CI 全绿）全部交付：`freecad_threaded_flange_block_v14`（`vol_rel=2.820e-16`、`bbox=0.0 m`、`pm_rel=5.057e-16`，双 `CosmeticThread` 重载保留）与 `freecad_assoc_curved_bracket_v14`（`vol_rel=4.951e-06`、`bbox=9.000e-10 m`、`pm_rel=2.046e-05`）**2/2 `final_reload` `PASS_CORE_STRICT`**，以及真跨端无状态 L4 编辑回执（`sk_arc_path.arc_radius` `65 → 75 mm`，`session_cleared=true`、`candidate_count=1`、`surf_bracket` Pappus 偏差 `3.661e-11 m²`、`task_satisfied`）；③ 预编译执行层继续保持 `v0.35.2` 经校验的 10 文件零 Interop 白名单二进制（SHA-256 `d7d505505ca91785d17c76fd06766b5941b163aa043d5494a825db811a1d0d0f`）。
- **`v0.35.2`（2026-12-31）**：**`Profile 1.4` 自动化逆向导出关联闭包 + `CosmeticThread`/`Draft` 自动映射 + 评估器惯量密度归一补丁版**——修平 Phase 5 `Route 2 Batch 2` 实测暴露的 3 项 `B_adapter_export` 与评估器小问题：① **`scripts/evaluate_crosscad_rebuild.py`**：`_extract_mass_values` 自动解析 `density_kg_m3` 或 `mass/volume`，将实测主惯量统一除以 `meas_density` 换算为 $I/\rho$（$\text{m}^5$），消除对 Creo/CATIA `baseline.json` 的 `999×` 误报并兼容异密度材质与无 `mass` 旧单测 mock；实机直跑 `creo_threaded_manifold_block_v14`（`pm_rel=1.292e-7`）与 `creo_assoc_curved_mount_v14`（`pm_rel=3.344e-5`）直接输出 **`tier=core_strict`**；② **`SolidWorksService.Analyze.cs`**：新增 `CosmeticThread` 完整只读回读（`ICosmeticThreadFeatureData` + `ct.Edge.GetTwoAdjacentFaces2()` 柱面/端面、`placement`、`callout`、`blind_depth`/`through` 及父特征面兜底）、`RefPoint` 与用户 `RefPlane` 祖先回读、`ReadSketchPlane` `support_name` 及闭合 `ISketchSpline` `closed: true` 标记；③ **`adapters/claude/thin_ir_mapper.py` & `crosscad_export.py`**：新增 `_cosmetic_thread_node`（盲端缺 `start_face` fail-closed、`HoleWzd` 下防重复映射）、闭合 `spline` 去尾重复点并置 `closed=True`、`surface_sweep` 按树顺序优先 emit `path_sketch`、`draft` Layer 0→1.3/1.4 归一化以及基于 `artifact` 的 **`driving_radius` / `sketch.ref.attach`（`curve_normal` & `point_on_curve`）** 自动恢复；实机 `r2b2_valve_manifold`（`VOCABULARY_GAP` 清零、`12/12` `PASS_STRICT_EXTENDED`、`cg=1.648e-16 m`）与 `r2b2_curved_sensor_mount`（零缺口零警告、`6/6` `PASS_STRICT_EXTENDED`、`dV=0.0000%`、`R=70→80 mm` `candidate_count=1` `bbox_max_x: 0.075→0.085 m`）双双闭环；④ 新增回归测试 `test_v0352_export_v14_and_evaluator.py` 并登记为第 68 步离线门禁（**68/68 PASS**、L1 **58/58 PASS**）。
- **`v0.35.1`（2026-12-30）**：**Profile 1.4 导出升级 + 复杂自由曲面与面圆角有界收敛加固补丁版**——汇总 `v0.35.0` 之后的 `c385d09` 与 PS5 DualSense 复杂工业曲面逆向实战沉淀的 **9 项 100% 通用（零用例硬编码）内核加固**：① **多截面 `SurfaceBoundary` 空间排序与方向对齐放样**：混合 2D/3D 断面排序后通过 `ISketchSegment.Select4` 对齐 `InsertLoftRefSurface2`（规避 `InsertNetBlend2` 传 `EXTSKETCHSEGMENT` 的 `RPC_E_SERVERFAULT`），外颊偏差 **`3.872 → 0.017 mm`**；② **`face_fillet` 有界求解（`SolidWorksService.Features.cs`）**：增加 `20s` 硬预算（`ffBudgetMs = 20000`）、最小半径下限 `1.5e-4`、`6–8 mm` 邻近过滤与候选去重/数量上限，根治多面壳体滚球圆角 `O(|F|·|E|)` 膨胀至 **`15.5 GB` 内存暴涨假死**；③ **`mirror_body` 子片续接与过时直通覆盖**：`isPureOffsetOrExtendSubpatch`（`minAbsDot = 0.75`）沿平滑等距/延伸子片扩展并拒绝约 90° 切割管，分片外板镜像覆盖率由 `1.9%` 提升至 `100%`；④ **`TrimSurface` 相对极性反转保护、烟囱清理与零等距延伸分裂**：新增 `selectedPickBaselineDists`、`invKeepSet`、拾取点血缘消歧、`tryHoleRim3PtPlaneSplit` 与 `tryTempExtendedToolSplit`（**并修复 `beforeTmp` 混用 `bVisibleOnly=true` 与 `false` 误删 `tempHiddenTrimBodyNames` 隐藏旁观片体的隐患**）；⑤ **`knit` `openEdgesTouch <= 0.38 mm` 预过滤与 `surface_sweep` `hasPathEdges` 边路径扫描支持**；⑥ 同步纳入 `c385d09`（`crosscad_export` / `crosscad_package` 升级 `Profile 1.4` 及 SW2024 `24/24` 冒烟基线）；离线门禁 **67/67 PASS**、L1 **58/58 PASS**、实机冒烟 `T1,T10,T17..T24` **10/10 PASS**。
- **`v0.35.0`（2026-12-30）**：**正式升锁 `CrossCAD-IR v1.4.0` 里程碑版（`Profile 1.4.0` 冻结收口）**——① `requirements.txt` 正式锁定 `crosscad-ir @ git+https://github.com/wudahua/CrossCAD-IR@v1.4.0`（40 节点 `frozen`，`CrossCAD-IR` PR #85 / #87）；② `server_info.crosscad.profiles_supported` 更新为 `["1.4", "1.3", "1.2", "1.1", "1.0"]`，`.github/workflows/ci.yml` L1 门禁标题同步更新为 `58/58`；③ 同步更新 3 处单测断言（`test_v0300` / `test_v0350` / `test_v0351`）与 `README.md` 互通矩阵基线（L0–L2 **58/58** · `20` 套 `handoff/` · L3 **107** 证据 / **101** 矩阵 · L4 **158/158**，`r2_04_v14` 三端 **6/6 `task_satisfied`**）；④ 完整包含 `v0.34.6` 的 RFC-003 Stage 3 关联建模（`7751197`）与 `strict_extended` 异密度 `I/ρ` 归一（`42a56e7`）；离线门禁 **66/66 PASS**、L1 **58/58 PASS**。
- **`v0.34.6`（2026-12-30）**：**RFC-003 Profile 1.4.0 Stage 3 关联建模闭环与 `strict_extended` 异密度 `I/ρ` 归一补丁版（`7751197` + `42a56e7`）**——① **`7751197`**：`ir_schema.py` 对盲端 `cosmetic_thread` 缺 `start_face` 拒绝；`SolidWorksService.Features.cs` 修复 `swRefPointAlongCurvePercentage` 使用 `0..100`、新增 `target_point_json` 确定性消歧曲线起止端并用 `IRefPoint.GetRefPoint().ArrayData` 校验防误吸附原点，`parallel_through_point` 支持倾斜方向面（`orient_xdir_json`/`orient_ydir_json`）与 `target_normal_json` 偏移符号；`SolidWorksService.Sketch.cs` 新增 `lock_arc_polar` 与 `anchor_to_ref_point` 原子约束并完成 `lowering.py` / `compiler.py` / `tool-schemas.json` / `server.py` 接线。SolidWorks 32.4.0 实机达成 L1 **58/58**、`r2_04_v14_associative_curved_frame` 清会话改 `R: 80→90 mm` **`candidate_count=1`** 与 7/7 解析不变量全绿（`CrossCAD-IR#85`）、5 件 `1.4` 正例 `final_reload` **5/5 全绿**；② **`42a56e7`**：`compare_parts` 在 `strict_extended` / `feature_level_strict` 下遇到异密度正密度文档时自动按 `I/ρ`（`norm_max_diag`/`norm_max_prod`）判门并单列 `density_mismatch=true(A=...,B=...,ratio=...,inertia_gated_on=I/rho)`，同步写入 `analysis-artifact.schema.json` 与 `recipe-usage.md`，消除带材质原件 vs 无材质重建件误挂（`test_v0356_strict_extended_density_norm.py` 5/5 覆盖）；离线门禁 **66/66 PASS**。
- **`v0.34.5`（2026-12-30）**：**`from_offset` 重试防静默丢失、回滚诊断刷新、混合树下游 IR 草稿与诊断提示补丁版（`dc9b1dc`）**——① **N1（P0）**：修复 `SolidWorksService.Features.cs` 中 `cut`（`allowDirectionRecovery`/`through_all_both`/`ISketchRegion('all')` 双向）与 `boss`（`ISketchRegion('all')`）重试分支丢失 `offsetReverse`/`translateSurface`/`startCond`/`fromOffset`/`fromOffsetReverse` 的缺陷；`thin_ir_mapper.py` 归一化负 `from_offset`（`abs` + 翻转 `from_offset_reverse`）并对缺失非零偏移 fail-closed（`RESOLVER_GAP`）；`compiler.py` 在 `EXTRUSION_FAILED` 中附带 `from_offset` 与 `checkpoint_path` + `resume=True` 提示。SW 2024 实机验证超界 `c4` fail-closed、3 个有效偏移盲切往返 `rebuild` 8/8（3.70s）`compare_parts` **`PASS`**（`1-18-48-32 EXACT`，`dV=0.0000%`，`dA=0.0000%`，`cg_distance=2.08385e-19 m`）；② **N2（P1）**：`SolidWorksService.FeatureWorks.cs` 在 `EditRollback` 后重扫活跃特征树，记录 `full_tree_downstream_native_count` 与 `scope_rolled_back`，并在 `downstreamNativeAfterImported.Count == 0` 时同时汇报 `bspline` 与 `other` 计数（312 面实机 `close_document` 超时，当前由 Release 编译 + 源码契约单测保障）；③ **N3（P1）**：`thin_ir_mapper.py` 新增 `skip_imported_placeholders: bool = False`，混合 `BaseBody` 树保持 `ir.graph = null` / `status = "failed"` fail-closed 同时输出 `enrichment["downstream_ir_draft"]`（`DRAFT_REQUIRES_BASEBODY_REPLACEMENT` + `__PLACEHOLDER_IMPORTED_BODY__`）；④ **N5/N6（P2）**：`server.py` 将分页重试收敛为单条 `features_page_auto_tuned=resolved_after_retry(...)`（或 `partial_after_retry(...)`），`server_info()` 新增 `connection_state` 与 `connection_note`；离线门禁 **66/66 PASS**。
- **`v0.34.4`（2026-12-30）**：**多实体 `Scale` 与草图推断吸附高危修复 + `verified` 契约补齐 + 密度同步与 `RFC-003 (Profile 1.4.0)` SW 侧预实现补丁版**——汇总 `v0.34.3` 之后 4 个提交：`1aaa11e` 修复 `thin_ir_mapper._scale_node` 丢弃单元素 `scale.bodies` 导致多实体件静默缩放全部实体（`dV=-77.78%`）的缺陷并支持未映射 fail-closed，同步加固 `SolidWorksService.Surface.cs`（显式 `bodies` 零匹配报 `BODY_NOT_FOUND` 并附可选列表、部分匹配报 `bodies_unmatched=`、省略 `bodies` 且无实体时兜底片体），实机双实体往返 **`PASS dV=0.0000%`**；`1f5ffcc` 补齐 `sketch.ref.plane` `{origin,normal}` 归一化并在冻结坐标草图创建区间关闭 `AutoInference`/`InferenceMode`/`swSketchInferFromModel`，推动 CATIA v1.3 两套原生交接包（`CrossCAD-IR#80`）双绿 **`PASS_CORE_STRICT`**（`vol_rel` `1.37e-9` / `8.99e-8`）；`da5d918` 将 `PASS_GEOMETRY_EQUIV_ZERO_AREA` 正式写入 `analysis-artifact.schema.json` 与 `recipe-usage.md`、`Scale` 参数提升至 `parameters[]`、`mid_plane`/`through_all_both` 省略 `reversed` 消除噪声告警、`compare_parts` 严格 `FAIL` 追加零面积重试提示；`3011f07` 预实现 `RFC-003 (Profile 1.4.0)` 四大原语（`cosmetic_thread`/`hole.thread` 实机 `dV=0, dA=0`、`hole.points[]` `rel_err=1.44e-16`、`driving_radius`、`sketch.ref.attach` 3/3 `COMPLETED`）并新增 `rebuild_from_ir(sync_material_density=True)` 与 `compare_parts(density_normalized=True)`；离线门禁 **66/66 PASS**。
- **`v0.34.3`（2026-12-30）**：**`End Shaft.SLDPRT` 全自动闭环补丁版（`2428df8`）**——① `via_boss_then_subtract=True` 未显式指定 `near_tangent_policy` 时默认 `"snap"`（防止 `SWBODYCUT` 近切卡死），清理 `execution_client.py` / `server.py` / `ToolController.cs` / `tool-schemas.json` 中自相矛盾的提示并在 `snap` 警告注明零面积退化面会被消除；② `compare_parts` 新增 `ignore_zero_area_faces: bool = False`，未匹配面全为 `|area| < 1e-10` 时输出 `zero_area_sliver_only=true(count=N)` 并升级为 `PASS_GEOMETRY_EQUIV_ZERO_AREA`（纳入 `base_body_only` 覆写保护）；③ 全链路补齐 `Scale`（`IScaleFeatureData` 回读、`InsertScale` 执行、IR `scale` 节点校验/下推、`thin_ir_mapper` 自动映射）及 `partial_nodes` 的 `near_tangent_policy="snap"` / `partial_graph_flags`。SW 实机验证 `End Shaft.SLDPRT`：`Scale2` 读回 `factor=0.45`、`save_analysis` 全自动输出 **`ir=unverified | ir_nodes=19`**、`rebuild` **19/19（22.67s）**、`compare_parts(strict, ignore_zero_area_faces=True)` **`PASS_GEOMETRY_EQUIV_ZERO_AREA`**（`dV=0.0052%`、`dA=0.0040%`、`cg=3.19e-7 m`、`norm_max_diag=0.0087%`、`MISSING: i=29 surf; i=30 surf`）、`via_boss_then_subtract`（无 `near_tangent_policy`）自动捕捉完成 **19/19（19.70s）**；离线门禁 **66/66 PASS**。
- **`v0.34.2`（2026-12-29）**：**删除损伤审计漏报修复 + `guard_03` fail-closed + `crosscad-ir@v1.3.2` 升锁 + Route 2 修复与单进程 `pytest` 门禁补丁版**——汇总 `v0.34.1` 之后 5 个核心提交：`20ad050` 增强 `delete_feature` / `edit_feature` 的 `BuildDeleteImpactAudit`（新增 `PresentFeatures` 快照、`body_loss_detected` `1->0`、`mass_lost` `-100%`、`downstream_features_removed` / `downstream_features_suppressed`、`unintended_children_removed`，置 `verified=false` + `DAMAGE_WARNING=`，SW 实机双路径复现命中）；`a029dd0` 修复 `test_v0350_helix_sweep_and_readback.py` 全局 `lowering.node_feature` 污染并新增 `single_process_full_pytest` 离线门禁（**66/66 PASS**），加固 `step_industrial_benchmark.py`（默认保护既有打开文档、去除硬编码路径、STEP 落定等待与重试）及 `calibrate_p2b_profile13_sw.py`；`cacca20` 修复钣金显式 `sketch_frame` 切除方向与 `FindBodyByName` `IBody2.GetFeatures()` 唯一匹配兜底（`CrossCAD-IR#75` 12 份实机回执 11/12 通过）；`cdfdc17` 依赖升锁至 `crosscad-ir@v1.3.2`（RFC-002 正式 `L0–L4 ✅`，SW `9/9`）；`b780b8f` `modify_dimension` 增加 `SetSystemValue3` 返回码、从动尺寸拦截与重建错误自动回滚（Pilot #0 `guard_03`）。
- **`v0.34.1`（2026-12-29）**：**混合树 `BaseBody` 逆向诊断与安全防护补丁版 + `crosscad-ir@v1.3.0` 升锁 + 螺旋扫掠/曲面收敛与 L4 修复汇总**——`save_analysis` 对混合 `BaseBody` + 原生树保持 fail-closed 同时输出 `imported_features`、`partial_skeleton`（实测 `料盒` 25/26）、`missing_anchor_features` 与 `recommended_next_steps`；`recognize_features` 缺少 `swbrowser.sldedb` 时自动降级 `allow_wizard_holes=false` 并新增 `rollback_to_feature` 与 `HYBRID_TREE_DOWNSTREAM_NATIVE_FEATURES` 结构化诊断；`delete_feature` / `edit_feature` 新增 `dry_run=True` 只读依赖预检与删除后撕裂/错误特征审计（置 `verified=false` + `DAMAGE_WARNING`）；`loops` / `decompose_25d` 支持 `to_feature` 回退隔离与拔模/非解析边细分统计；`features` 支持可调 `rollback_budget_s` 与缺失锚点清单；新增非阻塞 Win32 模态弹窗检测 `modal_dialog_blocking` 与 `imported_basebody_reverse` 能力注册；并入 Profile 1.3 / `crosscad-ir@v1.3.0`、`AGENTS.md`、螺旋扫掠 `via_boss_then_subtract`、80-hop 多体分割血缘及 L4 `Thickness@` / `auto_dimension` 修复，离线门禁 **65/65 PASS**。
- **`v0.34.0`（2026-12-28，里程碑版）**：**P2-A 三方原生纯 Layer 1 装配级 L3 双向全闭环正式达成 + P2-B Profile 1.3 前置标定收口**——`evaluate_crosscad_rebuild.py` & `crosscad_evidence.py` 对齐 `CrossCAD-IR` PR #38 `assembly_metrics` 契约；补齐原点 `datum_plane` 法向推导（`ir_schema.py`）与嵌套子装配子件节点 ID 映射（`compiler.py`）；先后通关 CATIA 二期进阶装配（PR #41，2/2 `0.0 m / 0.0°`）与 Creo 首个原生装配 `creo_stepped_bushing_assembly`（PR #42，`vol_rel=4.22e-16` / `3/3 solved`），推动 `CrossCAD-IR`（`b91f943`）达 **79 份证据 / 73 条记录 / 9/9 链路 100% `PASS_CORE_STRICT`**（SW 侧 **25/25**）；含 P2-B Profile 1.3 `draft`/`rib`/C1 实机真值表（[P2B_PROFILE13_SW_CALIBRATION.md](docs/P2B_PROFILE13_SW_CALIBRATION.md)），离线门禁 **61/61 PASS**。
- **`v0.33.3`（2026-12-28）**：**修复 SW2026 `s09_countersink_bracket` 闭合圆形样条边锚点匹配失败、`step_industrial_benchmark.py` Windows 文件锁冲突与升级依赖同步缺口**——`resolver.py` 与 `SolidWorksService.Analyze.cs` `BuildEdgeJson` 支持闭合圆形 `spline`/`other` 边的接缝点直配与 `π·D` + 四分点共圆性校验（回写 `center`/`radius`/`axis`，保持 fail-closed）；`step_industrial_benchmark.py` 改为 `mkdtemp` + `finally` 先关文档再删目录、单样本 `try/except` 隔离、动态读取 `sw_version`/`mcp_version` 并新增 `--skip-external`/`--external-dir`；`upgrade_mechdog.ps1` 自动执行 `pip install -r requirements.txt`（支持 `-SkipPipSync`），离线门禁扩至 **61/61 PASS**。
- **`v0.33.2`（2026-12-28）**：**修复两份 2026-12-28 一线反馈报告全部问题 + `crosscad-ir@v1.2.1` 升锁 + P2-A/P2-B 前置收口**——修复默认 `search` 模式下 `capture_view(return_image=True)` 单图/四视图 `TextContent`/`ImageContent` 崩溃并清除 `60-tool` 硬编码；修复 `analyze_assembly(faces, space="world")` 平面方程常数 `d` 未更新（`max |n·p-d| = 0.000e+00`）与 `surface_normal_raw` 旋转；修复装配体 STL 导出拆分假成功与 `DocumentType`/`Features` 失真（自动启停 `swSTLComponentsIntoOneFile`/`swSTLDontTranslateToPositive`，强校验磁盘存在性与非零字节，回执写入 `result_geometry`）；新增 `NO_SOLID_BODIES`、`BaseFlange.OverrideKFactor` 与 `LONG_OP_TOOLS` 300s 超时；并入 P2-A `assembly_metrics`/`--package` 评估器、`sw_multi_mate_bracket_assembly`（`CrossCAD-IR` PR #29/#34 已合入）与 P2-B Profile 1.3 实机真值表（[P2B_PROFILE13_SW_CALIBRATION.md](docs/P2B_PROFILE13_SW_CALIBRATION.md)），离线门禁扩至 **60/60 PASS**。
- **`v0.33.1`（2026-12-28）**：**CrossCAD-IR PR #25 全部 3 套 CATIA V5 交接包（含首套三方纯 Layer 1 装配 `catia_block_pin_assembly`）实机复核 3/3 `PASS_CORE_STRICT`**（[PR #26](https://github.com/wudahua/CrossCAD-IR/pull/26) 已 squash 合入 `de7f788`，`catia -> solidworks` **7/7**）；修复椭圆→圆放样对齐连接器（`EXTSKETCHSEGMENT` + `Select4`）、CrossCAD `rib` 规范化、装配 `manifest.json` `"entry"` 解包 / 单侧 `lock` 自动接地 / `cylinder` 轴心点 Pass 2；新增 [生产运维手册](docs/OPERATIONS_HANDBOOK.md) 与 [v1.0 契约冻结清单](docs/CONTRACT_FREEZE_v1.0.md)，离线门禁扩至 **57/57**，SW2024 SP4 实机冒烟 **24/24 PASS**。
- **`v0.33.0`（2026-12-28）**：`s01`–`s12` 全部 12 类工业参数化 STEP 基准件达成 **12/12（100%）L5 `PASS_STRICT_EXTENDED`**（薄壁盒 `mid_plane` 修复、法兰孔圆/45° 锪孔/多体回转路由与修饰特征诚实降级）；`evaluate_crosscad_rebuild.py` 免预处理直读 `CrossCAD-IR` 标准 `baseline.json`。
- **`v0.32.0`（2026-12-28）**：全量吸收 PR #3 三批共 10 个提交——512 槽 `RUNNING`-safe 操作回执池与 `checkpoint v2`、`ir_frame` 精确回放（新增 **`T24`**）、`fillet_policy="verified"` 覆盖证明、紧包围盒与主惯量标准化、IR 补丁账本与依赖安全切片，SW2024 SP4 实机冒烟扩至 **24/24 PASS**。
- **`v0.31.1`（2026-12-27）**：吸收 PR #4 消费端（`creo-analysis/1` / `crosscad-package/1` 解包、Layer 1 冻结草图旁路、`region_anchors` 旋转帧 + 多控制点 `var_fillet`），并统一默认分析工件目录为 **`.mechdog/`**（兼容历史 `.solidpilot/` 只读回退）。
- **`v0.31.0`（2026-12-27）**：启用 GitHub Actions CI（`windows-latest` 自动跑离线门禁 + CrossCAD-IR L1 38/38），补齐 `CLA.md`、`PROVENANCE.md` 与 `recipe-usage.md`。
- **`v0.30.0–v0.30.1`（2026-12-27）**：锁定 **`CrossCAD-IR v1.2.0`**，落地 SW-01/02/03（`extrude_direction_basis`、`surface_cut.side`、`var_fillet` 选项 A、`extensions_used`/`required`），达成 L0/L1/L3 100% 全绿认证。
- **`v0.27.0–v0.29.0`（2026-12-26–27）**：SW2026 一线反馈加固（Windows 8.3 短路径归一化、纯片体 `PASS_SURFACE_ONLY`、`GetMassProperties2` 高精度模式）、Wave 2 能力扩充（`screw` 螺距配合、组件阵列、自定义多边 `edge_flange`、2.5D 主轴对齐）与 CrossCAD-IR M1 导入底座。

<details>
<summary>查看 v0.1.0 – v0.26.13 历史更新与实机基线说明（点击展开）</summary>

- `v0.22.0–v0.26.13`：`step_to_sldprt` 正式工具化（`T15`）、批插与四视图（`T16`）、倾斜基准面二次曲线与边界曲面（`T17`）、3D 草图曲面拉伸拔模与圆形扫描（`T18`）、相交分割线 + 非平面删面 + 链式缝合（`T19`）、`PostTrimSurface` 正反极性裁剪（`T20`）、混合体索引一致性（`T21`）、`surface_finish_feature` 四象限复制与片体镜像（`T22`）、`hide_sketches_and_planes` 幂等隐藏（`T23`）。
- `v0.10.0–v0.13.0`：固定倾斜基准面（`CreatePlaneFixed2`）、扭转扫描、B-Spline 控制点精确写入、`recognize_features`（FeatureWorks + 3D Interconnect 守卫）、`brep_25d` 与 `quiddity 0.7.3` 融合。

- `v0.9.11–v0.9.17`：模型可见契约门禁、惯性积双口径（`solidworks_engineering` + `tensor_Ixy/Ixz/Iyz`）、`strict_extended` 六项门禁、原生 `set`/`origin` 配合、跨基准面 `add_dimension` / `FullyDefineSketch` / `sketch_mode`、多构造线 `revolve` 自动轴回读、0 实体纯曲面 `PASS_SURFACE_ONLY`、装配 `space="world"` 与 `pose_relaxed`、`recipe.material` 自动提取。
- `v0.8.0–v0.9.10`：自动 IR 生成器（含 3D `HoleWzd`、`FullRound` 完整圆角、`from_offset`、`region_anchors`、`curve_pattern.bodies`）、`width` 四面配合、`add_mates` 单次批建、600–800 面大件 `feature_map` 与装配分页软预算优化。
- `v0.1.8–v0.2.8`：原生曲面 Stage S1–S4（3D 草图、螺旋线、引导线扫描/放样、曲面加厚/缝合/修剪、`r9` 曲面持久引用）、钣金多边折边/褶边/斜接/闭合角、`create_hole_wizard`、曲线阵列。
- `v0.1.0–v0.1.7`：跨版本 `SolidWorksInteropResolver` 动态解析、Stage 1–4 证据/持久引用/有界修复/能力注册表、`MECHDOG_MCP_DISCOVERY=search` 5 工具模式、`cad_doctor.py` 与 `register_mcp.ps1`。

完整逐版本发布说明与二进制校验清单见 [GitHub Releases](https://github.com/wudahua/MCP_Solidworks_Mechdog/releases)。预编译 Release 的 `SHA256SUMS.txt` 同时包含执行层 ZIP 与 `MCP_Solidworks_Mechdog.exe` 单文件的 SHA-256（升级脚本对 ZIP 与 EXE 执行强制 fail-closed 双校验；源码自编译因构建路径不同哈希会变化）。

</details>

---

## 已知边界

- **职责边界（工程图）**：本 MCP 专注 3D 零件/装配建模、逆向 IR 与视觉验证；高阶工程图（如 `.SLDDRW` 图幅/比例/标题栏/标注自动化）由机械狗社区独立工程图 MCP **`Solidworks_AssetMate_MechDog`** 承接，不再在本仓库继续扩展。
- 并非所有 SolidWorks 特征与复杂几何组合都已实机覆盖；当前 **24 项**实机冒烟基线（`T1`–`T24`）已在 **SolidWorks 2024 SP4** 全量 **24/24 PASS**，**SolidWorks 2025 SP5 / 2026 SP0** 状态详见 [docs/LIVE_SMOKE_BASELINE.md](docs/LIVE_SMOKE_BASELINE.md)。
- `analyze_model(decompose_25d)` 面向 2.5D 棱柱体/台阶/孔/槽腔类哑实体，遇到含相贯样条边的非闭合端面会主动 fail-closed 降级为 `PARTIAL` / `UNSUPPORTED_GEOMETRY`，不输出不可重建的开口轮廓。
- `recognize_features`（FeatureWorks）在 3D Interconnect 虚拟链接件上会主动返回 `FEATUREWORKS_3D_INTERCONNECT_LINKED` 防止 COM 挂起，需先断开链接或提取实体后再识别。
- 执行层端口 `5001` 与上游 SolidPilot 默认端口 `5000` 隔离；SolidWorks COM 为单 STA 串行执行，两个服务不应同时驱动同一个 SolidWorks 实例。

---

## 参与开发与许可证

- **问题反馈**：欢迎在 [GitHub Issues](https://github.com/wudahua/MCP_Solidworks_Mechdog/issues) 提交实机复现报告、SW 版本信息与脱敏样例。
- **许可证**：保持上游 [GNU AGPL v3.0](LICENSE) 开源许可；上游及第三方组件保留各自许可。SolidWorks 软件、Interop 与商业许可不包含在本项目中。
