# MCP_Solidworks_Mechdog 0.26.12

![version](https://img.shields.io/badge/version-0.26.12-blue) ![license](https://img.shields.io/badge/license-AGPL--3.0-green) ![platform](https://img.shields.io/badge/platform-Windows%20x64-lightgrey) ![python](https://img.shields.io/badge/python-3.9%2B-blue) ![SolidWorks](https://img.shields.io/badge/SolidWorks-2024%20%2F%202025%20%2F%202026-orange) ![MCP](https://img.shields.io/badge/MCP-stdio-purple)

当前正式版 **`v0.26.12`**（2026-12-25，公开工具 **85** / `search` 发现模式置顶 **5** 工具，14 个资源 + 2 个模板，离线门禁 **47/47 PASS**，实机冒烟脚本 **`T1`–`T20` 共 20 项**，预编译执行层严格 10 文件白名单）。本版在 **PS5 手柄 A 级曲面 `[0..459]`（含 `handleEnds` 与 `whiteSurfaceEdgesVariableDepth`，323/323 纯 IR 从零实机重建 100% 通过）** 压测中沉淀 **7 项高阶自由曲面工程突破**：**① `surface_sweep` 实体边路径（`path_edges` / `path_edge_indices`）全链路打通**（`Analyze.cs` 提取 `IEdge`/`ILoop` 路径、`Surface.cs` 支持标准与圆形轮廓扫描边路径）；**② `BlendRefSurface` 回滚态外边界边读回与 2D/3D 截面-引导线自动分区**（及 `surface_boundary` 混合边+草图单调排序、未命中微边合成 3D 曲线与管状放样/扫描兜底）；**③ `surface_offset`（`AccessSelections` + `face_anchors`）与 `ruled_surface`（`GetEdges` + `edge_anchors`）精准锚点读回与重建**；**④ 分割实体节点纯片体相交分割线模式、`trim_surface` 多体自剪裁与 `delete_body` 合并体防误删保护**；**⑤ `split_line` 投影相交多面/邻近面自动兜底与 `delete_face` 去重/逐面删除兜底**；**⑥ `add_edge_feature` 面圆角同面展开、半径步降与多面缝合片体邻接面自动匹配**；**⑦ `resolver` 新增默认严格可按需开启的 `allow_coincident` 与 `allow_nearest_non_planar` 锚点消歧参数，并将 `delete_face`/`split_line`/`var_fillet`/分割实体节点纳入 `surface_producers` 契约**。在此基础上，当前分支 `fix/creo-ir-cut-revolve` 进一步补齐 **Creo → SolidWorks 通用 IR 复建能力**（回转轴重选、IR 坐标系法向补偿、圆角传播覆盖举证与端帽桥接守卫、非阻塞操作回执 `get_operation_status` 与写前 checkpoint v2、外挂修订补丁账本、紧包围盒与主惯性矩标准化），并在挖掘机履带底盘 526 节点原始 IR 实机复建中达成 **6/6 PASS（3 `core_strict` + 3 `approximated`）**。[实机冒烟基线](docs/LIVE_SMOKE_BASELINE.md) · [GitHub Release](https://github.com/wudahua/MCP_Solidworks_Mechdog/releases/tag/v0.26.12)

> 让 AI 客户端通过 MCP，直接在 SolidWorks 里创建与逆向重建**原生可编辑的参数化特征树**——不是死网格，也不是脚本录屏模拟。

**MCP_Solidworks_Mechdog** 是由 **[机械狗社区](https://mechdog.cn/about.html)** 发起并开源的本地 MCP 服务（stdio）。本仓库分叉自已归档的上游项目 [eyfel/mcp-server-solidworks](https://github.com/eyfel/mcp-server-solidworks)（SolidPilot，基线 `17656272`），围绕真实工程中的**执行可信度、逆向重建、大装配配合与 Feature Graph IR** 持续深度维护。它通过本机 .NET 4.8 单 STA 执行服务（默认端口 `localhost:5001`）封装 SolidWorks 官方 COM API（当前 85 个公开工具，并支持 `MECHDOG_MCP_DISCOVERY=search` 节省约 94.9% 上下文 Token），让 **WorkBuddy、Claude Desktop、Cursor、Codex** 等 AI 客户端能够直接在本机 SolidWorks 中生成、读取、修改、比较并校验 `.SLDPRT` / `.SLDASM` 原生模型。

- **适合**：参数化零件与多级装配建模、已有 `.SLDPRT`/`.SLDASM` 逆向分析与高保真 IR 重建回环、2.5D STEP/哑实体半自动反特征识别、钣金与基础曲面建模、批量改尺寸出变体与自动化质量/惯性核验。
- **不适合**：高度依赖手工交互的高阶自由曲面造型（如 `Boundary-Surface` / `Surface-Fill` / `DeleteFace` 等，规划在后续版本推进）、无本机 SolidWorks 与许可的纯云端建模、多客户端并发操作同一 SolidWorks 进程。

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
| **Feature Graph IR 与逆向回环** | 声明式零件/装配整图编译、外挂修订补丁账本（`patch_file`）、写前幂等断点续建（`checkpoint_path`）、非阻塞操作回执查询、分析工件生成与重建比较：`submit_feature_graph`、`get_operation_status`、`save_analysis`、`validate_ir`、`attach_ir`、`rebuild_from_ir`、`compare_parts`、`compare_assemblies` |
| **STEP / 哑实体反特征识别** | 单趟 STA 面/环/边提取、2.5D 半自动反特征（多台阶/圆孔/横孔/非圆通槽与盲腔/多实体/闭合性门禁）、**`quiddity 0.7.3` Rust 识别器融合（回转体 `revolve` + 圆角/倒角锚点）**、FeatureWorks 原生薄适配：`analyze_model(loops/decompose_25d/quiddity/step_fuse)`、`recognize_features` |
| **草图与实体建模** | 2D/3D 参数化草图（直线/圆/三点弧/槽口/闭合样条/B-Spline 导出/跨基准面标注与 `FullyDefineSketch`）、拉伸/切除（含 `from_offset` / `region_anchors` / 薄壁 / 拔模）、旋转（多构造线自动轴回读）、扫描、放样、筋、异型孔向导（2D/3D）：`create_sketch`、`add_sketch_entities`、`add_dimension`、`extrude_feature`、`create_hole_wizard` |
| **修饰、阵列与多实体** | 常半径/圆锥/完整圆角（`FullRound`）、倒角、抽壳、线性/圆周/曲线阵列（特征与多实体）、镜像、分割、组合、移动/复制实体：`add_edge_feature`、`shell_feature`、`create_pattern`、`surface_finish_feature(operation="mirror_body"\|"split_body"\|"combine"\|"move_copy_body")` |
| **钣金与基础曲面** | 基体法兰、草图折弯、边线法兰、褶边（`hem`）、斜接法兰、闭合角、实体转钣金；曲面拉伸/旋转（含 `surface_revolve` IR）/放样/平面、缝合、加厚、修剪与镜像曲面：`sheet_metal_feature`、`surface_feature`、`surface_finish_feature` |
| **大装配与配合** | 多层嵌套子装配自底向上重建、批插组件（多语言默认配置别名）、零部件阵列、标准配合 + `width` / `gear` / `set` / `origin` / `@assembly` 几何锚点配合、原生 `Belt/Chain` 皮带链特征、`add_mates` 批建、世界坐标面/边读取与 `pose_relaxed` 校验：`insert_components`、`add_mate`、`add_mates`、`create_belt_chain`、`analyze_assembly` |
| **工程图、图纸分析与导出** | DXF/DWG 图纸分析（带 `UP/DOWN` 折弯标注钣金展开图直接构建）、工程图视图与标注、STEP/IGES/STL/PDF/DWG/DXF 批量导出：`analyze_drawing`、`export_document`、`batch_export` |

<details>
<summary>查看详细能力边界矩阵（v0.14.1 稳定基线，点击展开）</summary>

| 能力域 | `v0.14.1` 已验证覆盖（SW2024 SP4 / SW2026 SP0） | 明确边界 / `v0.15+` → `v1.0.0` 路线图 |
|---|---|---|
| **实体特征** | 拉伸/切除（全 8 种终止条件 + 原生 `from_offset` + `region_anchors` + 薄壁）、旋转（`boss`/`cut` + 外部基准轴 + 多构造线自动轴回读）、扫描（含 **扭转扫描** `twist_ctrl`/`twist_angle`/`twist_turns`）/放样（引导线/相切控制）、筋、异型孔（2D/3D `point+axis`）、常半径/圆锥/完整圆角（`FullRound`）、倒角、抽壳、线性/圆周/曲线阵列（特征与多实体）、镜像、分割、组合、移动/复制实体、**STEP/哑实体全自动反特征识别**（`quiddity 0.7.3` 棱柱体/回转体零 `LoadFile4` 直出 + `brep_25d` + `run_step_to_sldprt` 6/6 全 L4 Gate D/E/F PASS） | 变半径圆角（`VarFillet`）、STEP Phase 4（沉头孔/孔阵列/筋/抽壳/多实体 L5 工业件） |
| **参数化草图** | 2D/3D 草图（直线/圆/圆弧/3点弧/矩形/椭圆/样条/直槽/弧槽/点 + **B-Spline 控制点/阶数/节点向量精确写入** + **任意固定倾斜基准面 `sketch.ref.plane`**）；跨基准面 `add_dimension`（附 `is_fully_defined` 与 `WARNING=OVER_DEFINED_SKETCH`）；**原点锚定 `FullyDefineSketch`**（`is_fully_defined=true` + 未达标告警透传）；`submit_feature_graph(sketch_mode="frozen"|"auto_dimension"|"fully_defined")` | — |
| **钣金特征** | 基体法兰（含开轮廓宽度/中面）、草图折弯、边线法兰（自定义轮廓与长度模式）、褶边（`hem`）、斜接法兰（`miter_flange`）、闭合角（`closed_corner`）、实体转钣金（`convert_to_sheet_metal`） | 钣金薄壁切除、成形工具 |
| **装配体与配合** | 多层嵌套子装配递归分析与自底向上重建（内容哈希去重）、批插组件（Gram-Schmidt 正交化 + 10 语种默认配置别名）、零部件阵列、标准配合 + `width` + `gear` + `set`（组件级 `lock`）+ `origin` + **`@assembly` 几何 `plane`/`circle`/`cylinder`/`line` 锚点**、**原生 `Belt/Chain` 皮带链特征**（`create_belt_chain` + IR `belt_chain`）、`add_mates` 单次批建、`compare_assemblies` `fixed_state` 与 `pose_relaxed` | `PathMate` 创建 |
| **基础与高阶自由曲面（Stage S1–S5-C）** | `surface_extrude`、`surface_revolve`、`surface_loft`、`surface_planar`、`surface_offset`、`surface_extend`、`surface_fill`、`surface_boundary`（NetBlend）、`delete_face`、`surface_cut`、`split_line`、`move_face`、`var_fillet`、`knit_surface`、`thicken`、`trim_surface`、`mirror_body`；**早绑定全量曲面定义读出 + B-Spline `control_points_2d`/`periodic` 读出 + `feature_map` 片体拓扑差分**、`save_analysis` 0 实体落盘、`compare_parts` 纯曲面 `PASS_SURFACE_ONLY` | 逐边 G1/G2 曲率连续性权重、`Indent` |
| **验证与工程治理** | `compare_parts`（`strict` / `geometry_equivalent` / `strict_extended` 六项判据 / `PASS_SURFACE_ONLY` + `dIxy/dIxz/dIyz` 分项与 `surface_orientation_flip_count` 面写向诊断）、`compare_assemblies`、惯性积双口径、节点级断点续跑、`server_info` 版本矩阵、**80 工具 / 337 离线单测 / 28 IR 词表全契约门禁** | 单客户端串行 STA 执行（不支持多客户端并发操作同一 SolidWorks） |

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
   & .\.venv\Scripts\python.exe -m pip install -r .\adapters\claude\requirements.txt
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
& .\.venv\Scripts\python.exe -m pip install -r .\adapters\claude\requirements.txt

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

## CrossCAD 互通字段约定（拉伸精度、选区锚点与方向）

- **拉伸/旋转精度与单位**：`save_analysis` 请求 `analyze_model` 的 `features` 与 `sketch` 时显式传 `precision=12`（默认 6 位会把非整微米深度如 `2.34375 mm = 0.00234375 m` 舍入成 `0.002344 m`）。`thin_ir_mapper` 保留 `depth`、`depth2`（米）、草图点/半径（米）、角度（弧度；下推到工具边界时 `math.degrees` 转度、不再二次舍入到 6 位）与阵列间距（米），基准面偏移/原点也不再 `round(..., 6)`。
- **方向 `reversed`（布尔值，始终显式输出）**：
  - 拉伸（凸台/切除）：`reversed` 相对草图的**规范法向**定义——`Front` 面 `+Z`、`Top` 面 `+Y`、`Right` 面 `+X`（非正交基准面取草图局部 `+Z` 并对齐规范正轴）。`reversed=false` 表示沿该规范法向挤出/去除（凸台与切除在特征分析与自动 IR 中均显式写出 `false` 或 `true`，不再省略 `false`）；`mid_plane` 对称拉伸几何上不受方向影响。
  - 旋转（凸台/切除）：`reversed` 为原生 `IRevolveFeatureData2.ReverseDirection`（即 `FeatureRevolve2` 的 `ReverseDir`），`false` 表示相对草图法向/旋转轴方向的默认正向旋转，`true` 为反向；特征分析与 IR 节点同样显式保留布尔值。
- **草图选区锚点 `region_anchors`**：
  - 向后兼容字段：`center`（三维模型坐标，米；旧版权重参考点，不保证在区域内）、`edge_count`、`perimeter`（米）。
  - 增量字段：坐标空间标记 `coordinate_space="sketch_local"`，`interior_point=[u,v]`（草图局部二维坐标，米，严格在外环内、所有孔外，`min_clearance` 米表示其到最近边界的距离），`interior_point_3d`（模型坐标米），`sketch_frame`（`origin` 米、`xdir/ydir/normal` 无量纲方向，均为模型空间向量，定义局部 `uv` 到模型坐标的映射），以及有序边界 `loops`（外环 `role="outer"` 在前、孔环 `role="hole"` 在后，含 `orientation`/`signed_area` 与按遍历顺序排列的 `edges`：`curve_id`、`u_min/u_max/start_param/end_param`（圆/弧参数为弧度）、`reversed`（`true` 表示沿源曲线参数递减方向遍历，`start_uv/end_uv` 始终以遍历顺序给出，坐标米）），并记录 `selection_index`（选区顺序）、`region_index`、`sketch_feature` 与 `owner_feature`。
  - 重选与失败语义：`SelectSketchRegions` 优先按 `sketch_local` 内部点包含关系匹配区域，不依赖 SW `GetSketchRegions()` 枚举序号，也不受锚点携带的旧 `center`/`region_index` 干扰；旧格式（仅 `center`）锚点继续按原逻辑匹配。导出或重选无法稳定求出唯一锚点时，明确返回/标记 `anchor_unresolved`（附原因），整组 `region_anchors` 失败关闭，绝不静默丢弃部分锚点或退回整张草图。
- **回转轴重选与共线构造线匹配**：退出草图后按显式 Selection Mark 重选回转轴并在 `FeatureRevolve2` 前校验选择集，支持原始 IR 轴线段与实际构造线端点不同但共线的匹配，轴缺失或歧义时明确报错拒绝静默误选。
- **草图坐标系法向补偿与冻结草图兼容**：`sketch_normal_reference="ir_frame"`（配合 `prefer_plane`）自动比对原始 IR `sketch.frame` 与 SolidWorks 实测草图法向并补偿拉伸/切除 `reversed`（排除 `mid_plane` 与 `through_all_both`）；`sketch_mode="frozen"` 提交原始 `crosscad-ir/1.0` 时自动旁路草图 `dimensions`/`constraints` 并输出审计提示。
- **双向拉伸语义校验、重叠轮廓诊断与外挂修订补丁账本**：补齐 `depth2`/`end2`/`through_all_both` 回读与完整性校验、拉伸方向冲突检测（`EXTRUDE_DIRECTION_CONFLICT`）、重叠轮廓奇偶区域提示（`OVERLAPPING_CONTOURS_EVEN_ODD_ADVISORY`）及多区域选区计数核验（`REGION_SELECTION_MISMATCH`）；`submit_feature_graph(patch_file=...)` 支持外挂声明式补丁（`apply_ir_patch`），保持上游只读原始 IR 零修改并完整记录修订来源。
- **圆角传播策略 `fillet_policy="verified"` 与覆盖举证**：支持 `legacy` / `strict` / `verified` 三种策略；对前序切向传播吞并的圆角通过邻接圆角面半径+空间距离几何举证判定 `ABSORBED` / `ALREADY_APPLIED`；内置平滑过渡轨排除、前序圆角端帽桥接限传播守卫（`g1_chain_crosses_prior_endcap_to_unscheduled_edge`）、被截短保留尖棱匹配（`okTrimmedShorter`）以及 `FALLBACK_NO_PROPAGATE` / `FALLBACK_PROPAGATE_REQUIRED` 自适应回退。
- **非阻塞操作回执与写前幂等断点续建（Checkpoint v2）**：C# 执行层新增不阻塞 STA 线程的内存操作回执端点 `GET /api/tool/operations/{id}`（含 `RUNNING` 防驱逐保护）与 MCP 工具 `get_operation_status`，Python 客户端在 HTTP 超时或 `409` 时自动轮询回执恢复；`submit_feature_graph(checkpoint_path=..., resume=True)` 在发起写操作前持久化 `pending_node`、`operation_id`、`document`、`server_instance` 与 `graph_sha256`，执行服务重启后自动对账真实特征树（`COMPLETED_RECONCILED`），杜绝超时重复建模与跨文档误续建。
- **有限面片解析、特征树高保真回读与标准化几何验收**：面解析器结合法向一致性、有限面片包围盒最近距离与平面/圆柱/圆锥评分消歧；特征回读修复正交化 `sketch.frame`、历史 `mirror.body_names`、圆角 `created_face_count`/`edges_unavailable` 以及曲线真实弧长 `length` 与端点弦长 `chord_length` 分离；`analyze_model("mass_properties", density=1.0, inertia_convention="physics_iso")` 直出归一化惯性张量、3×3 Jacobi 主惯性矩 `principal_moments`、主轴 `principal_axes` 与重根退化标记；零件与旋转组件总装支持 `bbox_mode="tight"` 精确解析极值包围盒；`near` 兼容数组/字符串并补充 `ReadFaces`/`ReadEdges` 分页游标 `next_offset`/`pagination_hint`；内置包根/`base_dir`/`ir_` 组件路径解析、`plan_safe_slices` 跨批次安全切片与 `scripts/evaluate_crosscad_rebuild.py` 包级验收评估器。

## 架构与离线验证

```text
WorkBuddy / Claude / Cursor / Codex (MCP stdio)
  → Python MCP Adapter (adapters/claude/server.py · 85 tools / search 5 tools)
  → Feature Graph IR + deterministic pycompiler (零二次 LLM 推理)
  → C# .NET 4.8 REST Execution Service (localhost:5001)
  → Single STA Thread → SolidWorks COM (动态 Interop 解析)
```

只有 C# 执行层接触 SolidWorks COM；离线回归命令：

```powershell
# 一键离线全量门禁（47 项：含单元测试、编译器、契约检查与工作树零污染）
& .\.venv\Scripts\python.exe .\scripts\crosscad_offline_gate.py

# 85 工具 / 14 资源 / 2 模板 / VERSION 同步门禁
& .\.venv\Scripts\python.exe .\adapters\claude\tests\test_schema_contract.py
```

> 离线测试通过不代表 SolidWorks COM 行为已验证；真实几何与配合回归需在目标 SolidWorks 版本上运行 `scripts/live_smoke_suite.py`（当前已扩充至 **`T1`–`T20` 共 20 项**，详见 [docs/LIVE_SMOKE_BASELINE.md](docs/LIVE_SMOKE_BASELINE.md)）。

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

- **`v0.13.0`（2026-12-22）**：攻克「纯 IR 化」3 块硬骨头——任意固定倾斜基准面（`sketch.ref.plane` + `CreatePlaneFixed2`）、扭转扫描（`sweep.twist_ctrl`/`twist_angle`/`twist_turns` + `swTwistControlConstantTwistAlongPath=8`）、B-Spline 控制点精确写入（`spline.control_points`/`order`/`knots`/`periodic` + `CreateSplinesByEqnParams2`）。
- **`v0.12.2`（2026-12-22）**：9 项 SW2024/SW2026 一线验收精准修复——`upgrade_mechdog.ps1` 动态发现 Release ZIP 资产名；`brep_25d` 识别单条闭合整圆 `spline` 内环；`open_document` 规范化 STEP 正斜杠路径；`recognize_features` 修正 `MBimport` 分类与 0 识别假 `COMPLETE`；`surface_feature(revolve)` 无轴 fail-closed；`thin_ir_mapper` 忽略树尾纯点/纯构造未消费草图；`submit_feature_graph`/`validate_ir`/`attach_ir` 增 `graph_file` + `base_dir`；`analyze_assembly(mates)` 标注皮带派生 `derived_from="belt"`；扩展 `find_doc_drift()`。
- **`v0.12.1`（2026-12-22）**：SW2026 双份实战反馈质量加固——`brep_25d` 轮廓闭合性门禁与显式降级 + 偏置草图 `frame`；修复 `swMateType_e=10` 为 `"gear"` 并补全全枚举；补齐 `surface_revolve` IR；`save_body_as_part` 哑实体风险告警、`compare_assemblies` `fixed_state`、`save_analysis` 显式 `rotation_order` 与 33 点隐式样条采样。
- **`v0.12.0`（2026-12-22）**：STEP 逆向原生特征树统一底座（Phase 0 + Phase 1 + 2.5D 深化）——新增 `recognize_features`（FeatureWorks 晚绑定薄适配 + 3D Interconnect 守卫）、`brep_25d` 非圆通槽/盲腔与多实体拆解、`cad-planner/step_reverse/` Gate D/E/F 验证器，SW2024 SP4 实机 3 件真实 `.STEP` 端到端 L4 `PASS_STRICT_EXTENDED`。
- **`v0.11.0`（2026-12-22）**：新增 `analyze_model(loops)` 单趟 STA B-rep 环提取与 `analyze_model(decompose_25d)` 2.5D 半自动反特征器。
- **`v0.10.0`（2026-12-22）**：稳定里程碑收口版——汇聚 `v0.9.0–v0.9.17` 全部大装配、参数化草图、高保真验证与自动 IR 演进，固化 12/12 SW2024 SP4 实机冒烟基线。

<details>
<summary>查看 v0.1.0 – v0.9.17 完整历史更新与实机基线说明（点击展开）</summary>

- `v0.9.11–v0.9.17`：模型可见契约门禁、惯性积双口径（`solidworks_engineering` + `tensor_Ixy/Ixz/Iyz`）、`strict_extended` 六项门禁、原生 `set`/`origin` 配合、跨基准面 `add_dimension` / `FullyDefineSketch` / `sketch_mode`、多构造线 `revolve` 自动轴回读、0 实体纯曲面 `PASS_SURFACE_ONLY`、装配 `space="world"` 与 `pose_relaxed`、`recipe.material` 自动提取。
- `v0.8.0–v0.9.10`：自动 IR 生成器（含 3D `HoleWzd`、`FullRound` 完整圆角、`from_offset`、`region_anchors`、`curve_pattern.bodies`）、`width` 四面配合、`add_mates` 单次批建、600–800 面大件 `feature_map` 与装配分页软预算优化。
- `v0.1.8–v0.2.8`：原生曲面 Stage S1–S4（3D 草图、螺旋线、引导线扫描/放样、曲面加厚/缝合/修剪、`r9` 曲面持久引用）、钣金多边折边/褶边/斜接/闭合角、`create_hole_wizard`、曲线阵列。
- `v0.1.0–v0.1.7`：跨版本 `SolidWorksInteropResolver` 动态解析、Stage 1–4 证据/持久引用/有界修复/能力注册表、`MECHDOG_MCP_DISCOVERY=search` 5 工具模式、`cad_doctor.py` 与 `register_mcp.ps1`。

完整逐版本发布说明与二进制校验清单见 [GitHub Releases](https://github.com/wudahua/MCP_Solidworks_Mechdog/releases)。预编译 Release 的 `SHA256SUMS.txt` 同时包含执行层 ZIP 与 `MCP_Solidworks_Mechdog.exe` 单文件的 SHA-256（升级脚本对 ZIP 与 EXE 执行强制 fail-closed 双校验；源码自编译因构建路径不同哈希会变化）。

</details>

---

## 已知边界

- **职责边界（工程图）**：本 MCP 专注 3D 零件/装配建模、逆向 IR 与视觉验证；高阶工程图（如 `.SLDDRW` 图幅/比例/标题栏/标注自动化）由机械狗社区独立工程图 MCP **`Solidworks_AssetMate_MechDog`** 承接，不再在本仓库继续扩展。
- 并非所有 SolidWorks 特征与复杂几何组合都已实机覆盖；当前 12 项实机冒烟基线已在 **SolidWorks 2024 SP4** 与 **SolidWorks 2026 SP0** 全量 **12/12 PASS**，**SolidWorks 2025 SP5** 详见 [docs/LIVE_SMOKE_BASELINE.md](docs/LIVE_SMOKE_BASELINE.md)。
- `analyze_model(decompose_25d)` 面向 2.5D 棱柱体/台阶/孔/槽腔类哑实体，遇到含相贯样条边的非闭合端面会主动 fail-closed 降级为 `PARTIAL` / `UNSUPPORTED_GEOMETRY`，不输出不可重建的开口轮廓。
- `recognize_features`（FeatureWorks）在 3D Interconnect 虚拟链接件上会主动返回 `FEATUREWORKS_3D_INTERCONNECT_LINKED` 防止 COM 挂起，需先断开链接或提取实体后再识别。
- 执行层端口 `5001` 与上游 SolidPilot 默认端口 `5000` 隔离；SolidWorks COM 为单 STA 串行执行，两个服务不应同时驱动同一个 SolidWorks 实例。

---

## 参与开发与许可证

- **问题反馈**：欢迎在 [GitHub Issues](https://github.com/wudahua/MCP_Solidworks_Mechdog/issues) 提交实机复现报告、SW 版本信息与脱敏样例。
- **许可证**：保持上游 [GNU AGPL v3.0](LICENSE) 开源许可；上游及第三方组件保留各自许可。SolidWorks 软件、Interop 与商业许可不包含在本项目中。
