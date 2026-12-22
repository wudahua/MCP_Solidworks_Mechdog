# MCP_Solidworks_Mechdog

面向真实 SolidWorks 逆向与三维建模任务的维护型 MCP 分叉。

本仓库分叉自 [eyfel/mcp-server-solidworks](https://github.com/eyfel/mcp-server-solidworks)（SolidPilot），上游基线为 `17656272ece24d33396e98114caedcce615d5011`。上游开源版已归档；本分叉用于持续修复真实项目中发现的执行可信度、装配、读取器和 Feature Graph IR 问题。

## 统一标识

- GitHub 项目：`wudahua/MCP_Solidworks_Mechdog`
- MCP 内部名称：`MCP_Solidworks_Mechdog`
- WorkBuddy MCP 注册名称：`MCP_Solidworks_Mechdog`
- 默认执行服务地址：`http://localhost:5001`

端口 5001 用于与默认占用 5000 的上游 SolidPilot 执行服务隔离。两个服务不应同时驱动同一个 SolidWorks 文档。

## 核心能力

- 零件草图、拉伸、旋转、扫描、放样、筋、圆角、倒角、阵列、镜像和钣金。
- 装配组件、变换、配合、结构读取与比较。
- 工程图创建、视图、标注和 STEP/IGES/STL/PDF/DWG/DXF 导出。
- `save_analysis → Feature Graph IR → rebuild_from_ir → compare_parts` 逆向回环。
- DXF/DWG 图纸分析（当前 `analyze_drawing` 仅对带 `UP/DOWN` 折弯标注的钣金展开图提供直接构建路径；其他图纸返回 `NOT_DIRECT` 并附完整分析供 `submit_feature_graph` 使用）及 `submit_feature_graph` 正向建模。

## 能力边界矩阵（`v0.12.1` 稳定基线）

| 能力域 | `v0.12.1` 已验证覆盖（SW2024 SP4 / SW2026 SP0） | 明确边界 / `v0.13+` 路线图 |
|---|---|---|
| **实体特征** | 拉伸/切除（`blind`/`through_all`/`through_all_both`/`up_to_next`/`up_to_surface`/`offset_from_surface`/`up_to_body`/`mid_plane` + 原生 `from_offset` + `region_anchors` + 薄壁）、旋转（`boss`/`cut`/`one_direction`/`mid_plane`/`two_direction` + 外部基准轴 + 多构造线自动轴回读）、扫描/放样（引导线/相切控制）、筋、异型孔（2D/3D `point+axis`）、常半径/圆锥/完整圆角（`FullRound`）、倒角、抽壳、线性/圆周/曲线阵列（特征与多实体 `bodies`）、镜像（特征与多实体 + `knit_surfaces`）、实体分割（`split_body`）、组合（`combine`）、移动/复制实体（含零位移 `MOVE_NO_EFFECT` 守卫）、**STEP/哑实体双引擎逆向框架（Phase 0 + Phase 1 + 2.5D 深化）**：`recognize_features`（FeatureWorks 原生薄适配）+ `analyze_model(loops/decompose_25d)`（非圆通槽/盲腔、切片合并、过渡面 `face_accounting`、多实体逐体拆解）+ `cad-planner/step_reverse/`（配对语料与 Gate E/F 验证器） | 变半径圆角（`VarFillet`）、自由曲面体全自动反特征、`quiddity` 融合与有界历史搜索（Phase 2–4） |
| **参数化草图** | 2D/3D 草图（直线/圆/圆弧/3点弧/矩形/椭圆/样条/直槽/弧槽/点 + B-Spline 阶数/控制点/节点向量导出）；Front/Top/Right/偏置面/翻转 frame 跨基准面 `add_dimension`（坐标 + 0 基 `entity_index`/`entity_index2`）；原生 `FullyDefineSketch` / `auto_dimension`；`analyze_model(sketch)` 求解状态（`under_defined`/`fully_defined`/`over_defined`）；`submit_feature_graph(sketch_mode="frozen"|"auto_dimension"|"fully_defined")` | — |
| **钣金特征** | 基体法兰（含开轮廓宽度/中面）、草图折弯、边线法兰（自定义轮廓与长度模式）、褶边（`hem`）、斜接法兰（`miter_flange`）、闭合角（`closed_corner`）、实体转钣金（`convert_to_sheet_metal`） | 钣金薄壁切除、成形工具 |
| **装配体与配合** | 多层嵌套子装配递归分析与自底向上重建（内容哈希去重）、批插组件（Gram-Schmidt 正交化 + 多语言默认配置别名 EN/ZH/RU/TR/DE/FR/JA/ES/KO/IT）、零部件线性/圆周阵列、标准配合 + `width` 四面配合 + `gear` + 原生 `set`（组件级 `lock`）+ `origin` 原点配合、`add_mates` 单次批建、装配 `faces`/`edges` 分页与 `space="world"` 世界坐标输出、轻化装配自动解析质量属性 | `PathMate` 创建、原生 `Belt/Chain` 特征创建（当前已支持识别 `belt` / `lock_to_sketch` 配合名） |
| **基础曲面与纯曲面验证** | `surface_extrude`、`surface_loft`、`surface_planar`、`knit_surface`（支持缝合成实体）、`thicken`、`trim_surface`、`mirror_body`、`r9` 曲面持久引用、`save_analysis` 0 实体无报错落盘、`compare_parts` 纯曲面 `PASS_SURFACE_ONLY` | **Stage S5 高阶自由曲面（`v0.11+`）**：`Boundary-Surface (NetBlend)`、`Surface-Fill`、`Surface-Offset`、`Surface-Extend`、`SurfaceCut`、`SplitLine`、`DeleteFace`、`MoveFace`、`Indent` 及曲面体 `feature_map` 差分 |
| **验证与工程治理** | `compare_parts`（`strict` / `geometry_equivalent` / `strict_extended` 六项严格判据 / `PASS_SURFACE_ONLY` + `torus`/`cone` 解析面配对）、`compare_assemblies`（可配置 `pos_tol_m`/`rot_tol_rad` + `mate_detail="full"` + `pose_relaxed`）、惯性积双口径（`solidworks_engineering` + `tensor_Ixy/Ixz/Iyz`）、`recipe.material` 自动提取、节点级自动断点续跑、`server_info` 版本矩阵、78 工具全契约门禁（`doc_drift` + `payload_drift` + `ir_schema_contract`） | 单客户端串行 STA 执行（不支持多客户端并发操作同一 SolidWorks） |

## 当前分叉修复

- `compare_parts` / `compare_assemblies`：拒绝同名歧义和同文档比较，移除路径打开失败后的基名回退；读回实际活动文档并输出标题、保存路径和 hash 前缀。
- `verify_state`：增加 `activeDocumentPath`，并正确报告 PART / ASSEMBLY / DRAWING 类型。
- 装配组件读取：支持 `ReferencePattern` 阵列实例，使用 `GetComponents(true)` 做树序优先、全量兜底对账；通过 `GetSuppression2()` 明确区分 suppressed、lightweight 和 resolved，避免把轻化组件误报为抑制。
- 错误诊断：增加可选 tool/stage/HRESULT/selected_count/required_count，adapter 不再丢弃这些字段。
- `add_edge_feature`：索引边通过目标 `IEntity.Select4` 和显式 `SelectData.Mark=1` 选择；新增 `select_all_edges` 与 `edge_conditions_json`（类型、无向轴平行、长度、中点距离），成功回执包含实际选中索引，零匹配与混用输入 fail closed。
- `exit_sketch`：支持尾草图显式退出和重建；IR 只在最后一个节点是 sketch 时自动追加，不改变消费草图的特征语义。面引用支持 `face_index`，并在 IR 节点日志记录法向、平面常数、面积和匹配距离。
- 装配非对称矩阵按 MCP 行主序与 SolidWorks 原生轴向量显式互转；显式 IR cut 方向禁止静默翻转，切除后强制重建再读取质量属性。`verify_state(allow_empty=true)`、SaveAs 目标占用诊断、Release 默认路径和 MCP server 版本均已补齐。
- 新增 `insert_components`、`set_component_transform`、`set_component_fixed`：支持 AddComponents3 批插入、13→16 变换显式转换及状态读回。
- 适配器默认 HTTP 超时为 120 秒（仍可用 `HTTP_TIMEOUT` 覆盖），避免慢速组件读取产生客户端假超时。
- 保存与导出响应返回执行守卫实际递增后的状态版本，避免下一次调用发生可避免的自动重同步。
- PathMate 读取为 `type="path"`；创建尚未开放。装配质量属性继续使用已验证代码路径 `analyze_model(mass_properties)`。
- `up_to_body`：IR 0.8.0-mechdog-draft 支持 `body_index`，C# boss 路径选择 SOLIDBODY、mark=1、UseFeatScope=false；cut 明确保留为缺口。
- `analyze_model(precision=6..12)`：默认 6 位兼容，严格重建可用 9 位；平面新增原始法向/点计算的常数项 `d`。
- `revolve.operation=boss|cut` 已接通 FeatureRevolve2.IsCut；thin revolve／thin extrude 支持 boss/cut、四种厚度方向及 IR 确定性下推，并通过 SolidWorks 2024 SP4 实机几何回归。R09 通过 7 个隔离零件验证规范化薄壁参数读回及 IR 校验／下推；普通旋转也输出 operation、angle、revolve_type 和反向标记。钣金薄壁切除仍明确拒绝。
- `save_analysis` 对含薄壁特征或普通单向旋转的零件自动生成完整 `unverified` IR：读取实际消费草图的全几何／frame，旋转使用唯一构造直线轴，并支持普通 blind／through_all／mid_plane 拉伸作为前置。R10 的 7 个薄壁零件和 R11 的 4 个普通旋转零件均完成全新文档重建及拓扑、体积、面积、质心一致比较。未知特征、非规范支撑、双向／中面／反向旋转或缺失引用会 fail closed（`graph=null`）；普通纯拉伸零件仍保留 `ir=null`，该切片不是通用全特征自动逆向器。
- 环阵列支持 `features` 多种子与真实生效的 `geometry_pattern`，编译器解析全部运行时种子名。
- 新增 `validate_ir`、`attach_ir`：确定性校验、源 hash 与文档类型核验、备份和原子写入，附着后只能为 unverified。
- 新增 `shell_feature` 与 IR `shell`：支持厚度、内外方向和移除面索引，mark=1 选面并验证特征树与几何读回。
- `v0.1.3` 跨版本互操作与实盘止血：
  - 新增 `SolidWorksInteropResolver`，启动时按 `SOLIDWORKS_INSTALL_DIR` → 运行中 `SLDWORKS` 进程 → COM 注册表 → 标准安装目录动态解析 `SolidWorks.Interop.*` 程序集（不再向输出目录复制或硬绑定 SW2024 interop），预编译执行层可直接适配 SW2024 / SW2026 等多版本。
  - Release 执行层 ZIP 自包含 8 个 NuGet 运行时依赖 DLL（不含 SolidWorks 自带 interop），干净目录解压即可启动。
  - 草图编辑态调用 `analyze_model(mass_properties)` 返回专用错误码 `ACTIVE_SKETCH_IN_EDIT` 并提示先调用 `exit_sketch`；线性阵列 `count2 > 1` 快速失败返回 `UNSUPPORTED_SECOND_DIRECTION`；适配器侧 `compare_parts`、`save_analysis`、`attach_ir`、`rebuild_from_ir`、`submit_feature_graph` 失败时统一抛出 `ToolError`（MCP `isError=true`），`validate_ir` 保持返回 `INVALID |`。
  - 修复 `SolidWorksService.Drawing.cs` `ReadSectionMetadata` 剖视图切面法向读取（`d[2],d[5],d[8]` → `d[6..8]`）；新增 `server_instance`、`update_stamp` 与 Windows 原子落盘有界重试（`atomic_io.py`）。
- `v0.1.4` 可信闭环（第一至第三阶段）：
  - **第一阶段（证据 + 逐轴 bbox + 独立双模式验证）**：C# `BuildBodySummary` 补齐 `body_count` 与逐轴 `bounding_box`，`verify_state` 补齐 `activeConfiguration` / `is_dirty` / `solidworks_version`；`save_analysis` 输出完整 `evidence` 块（含 `field_status`、`operations`、`snapshot_sha256`）与 `recipe.bbox`；新增 `cad-planner/validation/engine.py` 与 `validate_part_reconstruction`（模式 A 逆向自洽 + 模式 B 外部规格，保留 `PASS / FAIL / UNKNOWN`，不隐藏 `FAIL`）。
  - **第二阶段（稳定引用 + 写前守卫）**：新增 `ReferenceDocumentIdentity.cs`（`ISldWorks.IsSame` + 强引用 GUID 防跨请求 COM 包装漂移）、`capture_reference_evidence`（复用 `BuildFaceJson`/`BuildEdgeJson` 并核验含隐藏实体在内的单实体边界）、`durable_reference.py`（`RESOLVED / AMBIGUOUS / UNRESOLVED`）、`resolve_durable_reference`，以及 `create_sketch` / `add_edge_feature` 的 STA `reference_guard_json` 写前守卫。
  - **第三阶段（结构化有界修复闭环）**：新增 `cad-planner/repair/{engine,session}.py` 与 `run_bounded_repair`（确定性诊断 `depth` / `reversed` / `thin_thickness` → 结构化 Patch Proposal → Safety Gate → 专用新文档重建 → 独立再验证），按血缘持久化最多 2 轮预算（改 `run_id` 或以失败子件为根均不能重置），复用 Windows 原子落盘，绝不覆盖源 CAD 或源 artifact。
- `v0.1.5` 第四阶段支撑能力（纯 Python 增量，零 C# 改动，沿用 `v0.1.4` 实机验证执行层 EXE）：
  - **Capability Registry**（`cad-planner/capability/registry.py` + `get_capability_registry`）：6 阶段能力矩阵与权威源文件 SHA-256 指纹，支持 `CLEAN / DRIFT / UNBOUND` 漂移检测。
  - **Evidence-aware Context**（`cad-planner/context/engine.py` + `compile_evidence_context`）：`L0 / L1 / L2 / L3` 分层上下文，硬约束保留单位、方向/`reversed`、哈希与 `field_status`。
  - **成本统计 / 图纸 Evidence / 可重放记录**：新增 `cad-planner/cost/engine.py`（失败计入分子、缺失保留 `UNKNOWN`）、`cad-planner/drawing/evidence.py`（不替换现有 DXF reader，新增来源固定与独立验证）与 `cad-planner/replay/record.py`（区分 `replay_consistent` 与 `engineering_verified`）。
- `v0.1.6` 工程易用性与 Token 优化（纯 Python / 脚本增量，零 C# 改动）：
  - **可选 MCP `search` 发现模式（IR 主线置顶，5 工具）**：通过环境变量 `MECHDOG_MCP_DISCOVERY=search` 启用（默认 `full` 保持 60 工具向后兼容），常驻暴露 `ensure_ready` + `submit_feature_graph` + 3 个元工具（`mechdog_search_tools` / `mechdog_describe_tool` / `mechdog_call_tool`），`tools/list` 序列化体积由 95.6 KB 降至 4.9 KB（节省约 **94.9%**），同时保留完整 Pydantic 校验、`additionalProperties: false` 与 `ToolError` 语义。
  - **只读体检与一键注册**：新增 `scripts/cad_doctor.py`（7 项只读诊断：venv/MCP SDK、Release EXE + 8 NuGet DLL、残留 `SolidWorks.Interop.*.dll`、`localhost:5001/health`、SW 安装探测、僵尸进程与 UAC 权限一致性）及 `scripts/register_mcp.py` / `scripts/register_mcp.ps1`（自动合并 WorkBuddy / Claude / Cursor / Codex 配置，默认写入 `MECHDOG_MCP_DISCOVERY=search`，写入前强制 `.bak-*` 备份与原子落盘）。
  - **零件工艺知识包（Subskill / Recipe）**：新增 `cad-planner/subskills/`（`threaded-holes`、`fillet-chamfer-cnc`，`v0.2.2+` 新增 `surface-loft-knit`），通过 `recipe://subskill/index` 与 `recipe://subskill/{name}` 按需加载，示例 `.ir.json` 全部受 `pycompiler.ir_schema.validate` 离线门禁校验（工程图能力由独立专项项目 `Solidworks_AssetMate_MechDog` 承接）。
- `v0.1.7` SW2026 验收反馈闭环（纯 Python / 契约 / 文档增量，零 C# 改动，66 个 MCP 工具）：
  - **第四阶段剩余 3 项能力全面暴露为 MCP 工具**：新增 `compute_cost_report`、`build_drawing_evidence`、`validate_drawing_evidence`、`build_run_record`、`compare_replay_runs`；`get_capability_registry` 每个能力条目新增 `mcp_surface` 与 `mcp_tools`，并在 docstring 明确说明 `UNBOUND`（无基线，非漂移）/ `CLEAN` / `DRIFT` 语义。
  - **持久引用工作流大幅降门槛**：新增 `build_reference_request`（直接从 `capture_reference_evidence` 输出生成合法 `r8-request/1`）；`capture_reference_evidence` 升级为直接返回可一步 `json.loads` 的纯净 JSON（去除外层 Python repr 包装）并支持可选 `evidence_path` 原子落盘；`resolve_durable_reference` 在 docstring 内附最小可复制 `r8-request/1` 示例并支持直接传文件路径。
  - **错误与文档口径同步**：`analyze_drawing` 硬性失败统一抛 `ToolError`（`NOT_DIRECT` 保持正常结果）；明确说明 `analyze_drawing` 当前直接构建仅适用于带 `UP/DOWN` 标注的钣金展开图。
- `v0.1.8` 原生曲面路线 Stage S1 + S2（C# STA 执行层 + IR + `pycompiler` 全栈打通，69 个 MCP 工具，SolidWorks 2024 SP4 实机回归 R17/R18 4/4 PASS）：
  - **Stage S1（3D 草图 + 点图元 + 螺旋线）**：新增 `SolidWorksService.Surface.cs`（`create_3d_sketch`、`add_3d_sketch_entity` 支持 3D `line`/`spline`/`arc_3point`/`point`、`create_helix`），2D `add_sketch_entity` 补齐 `point` 收敛点；IR 新增 `sketch_3d`、`helix` 节点与 2D `point` 图元，运行时特征名自动传递。
  - **Stage S2（引导线 + 完整相切控制 Sweep / Loft + 圆管扫掠）**：`extrude_feature` 的 `sweep` 支持 `circular_diameter`（免截面圆管扫掠）、Mark=2 `guide_curves`、2D/3D 草图及 Helix 路径与 `merge_result`；`loft` 支持 Mark=2 `guide_curves`、`closed_loft`、`maintain_tangency`、起止相切类型/权重/反向与 `merge_result`。
  - **零常驻 Token 增长**：`MECHDOG_MCP_DISCOVERY=search` 仍维持 5 工具置顶，新增 `"surface"` 分类与中英文检索词。
- `v0.1.9` 原生曲面路线 Stage S3（71 个 MCP 工具，SW2024 SP4 实机回归 R19 4/4 PASS）：
  - **原生曲面建模与加厚/缝合/组合**：新增 `surface_feature`（`extrude`/`revolve`/`sweep`/`loft`/`planar`/`fill`/`offset`）与 `surface_finish_feature`（`knit`/`thicken`/`trim`/`extend`/`combine`）及 7 种 IR 节点；补齐纯曲面零件 `NOT_APPLICABLE` 校验语义。
  - **真几何包围盒**：`IBody2.GetExtremePoint` 六向极值替代粗略 tessellation bbox，显著提升自由曲面件包围盒精度。
- `v0.2.0` 原生曲面路线 Stage S4（SW2024 SP4 实机回归 R20 2/2 PASS）：
  - **曲面持久引用（`r9-evidence/1` & `r9-request/1`）**：扩展稳定引用至圆柱面（`cylinder`）、3×3 UV 采样自由曲面（`bspline`）与接缝角无关圆边（`circle`）；`CheckReferenceGuard` 自动分发 `r8`/`r9`，100% 向后兼容 `r8`。
- `v0.2.1` Stage S1–S3 逆向特征树提取与闭环升级（SW2024 SP4 实机回归 R21 8/8 提取器 PASS）：
  - **逆向特征提取**：`SolidWorksService.Analyze.cs` 补齐 3D 草图、点图元、`Helix`、`Sweep`、`Loft`/`NetBlend`、`Surface-Extrude`、`Knit`、`Thicken`、`Combine` 提取及参数回环验证；Capability Registry 中 S1–S4 全部晋升为 `verified_sw2024`。
- `v0.2.2` 真实复杂曲面模型实机压测与 Loft 相切修复（SW2024 SP4 实机回归 R22 2/2 PASS）：
  - **`ILoftFeatureData.ModifyDefinition` 与 `"default"` 相切**：补齐 `swBoundaryBossTangency_Default`（code `6`）全栈支持；新增 `surface-loft-knit` 工艺子技能（`recipe://subskill/surface-loft-knit`）。
  - **复杂实件基准**：无人机桨叶 `P03` 体积误差 **0.008%**（`25,483 mm³` vs `25,481 mm³`）、三轴最大包围盒误差 **3 µm**、`R1.269 mm` 桨尖圆角与 28 个 B-Spline 面上的 `r9` 中心孔引用全通过；护卫舰球鼻艏 13/13 节点闭环缝合为水密实体 `54.8748 m³`（长度误差 `0.0 mm`、宽度误差 `0.025%`）。
- `v0.2.3` 平面无关旋转特征轴选择与多零件装配压测（SW2024 SP4 实机回归 R23 5 零件装配 E2E PASS + SW2026 34.0.0.5070 双机跨版本验收 PASS）：
  - **平面无关 `revolve` 轴选择**：`SolidWorksService.Features.cs` 改为直接匹配 `ActiveSketch.GetSketchSegments()` 中的 2D 草图线段端点，修复在 `Right`/`Top` 基准面上旋转轴选择失败的问题。
  - **5 零件指甲刀装配基准**：5 个独立零件全部从零建出（`P01` 铆钉 `0.014%` 误差含 2 处 `r9` 圆边倒角、`P03`/`P04` 钳口 `0.282%`/`0.143%`、`P05` 指甲锉 `0.024%` 含 2 处 `r9` 圆边圆角、`P02` 压柄 6/6 节点），5 零件装配体体积完全守恒（`3491.850 == 3491.849 mm³`），整体重心偏差 `0.601 mm`。
  - **SW2026 跨版本实机复验**：两台独立 SolidWorks 2026（`34.0.0.5070` 中文版，干净目录 0 interop DLL）均通过动态 Interop 连接、`Right`/`Top` Plane `revolve` + `r9` 圆边倒角、3 截面曲面放样封口缝合实体与浮动配合求解验收。
- `v0.2.4` SW2026 双机验收反馈闭环与 mate 锚点缓存优化：
  - **修复 `exit_sketch` 后 `extrude_feature(boss/cut)` 失败**：`SolidWorksService.Features.cs` 在 `ActiveSketch == null` 时支持显式 `sketch_name` 或回退选取特征树最后一个顶层 `ProfileFeature`，使「显式退出草图 → 拉伸/切除」与「自动退出草图」两条流程一致可用，并在失败信息中输出实际 `profile_sketch`。
  - **单一权威版本号 `VERSION` + 防漂移门禁**：新增仓库根 `VERSION` 文件，统一 `MCPServer.version`、`save_analysis` 的 `analyzer_version` 与 `build_run_record` 的 `server_version` 默认值，并在 `test_schema_contract.py` 加入 `VERSION == server.py == README.md` 离线断言。
  - **契约与诊断细节收口**：`resolve_durable_reference` docstring 同步升级至 `r9-evidence/1` / `r9-request/1`（保留 `r8` 向后兼容说明）；`tool-schemas.json` 与 `feature-graph.schema.json` 补齐 `loft` 切向 `'default'` 描述；`create_helix` docstring 注明中文界面本地化特征名规则；`SurfaceFinishFeature` 触发 `FillVolume` 兜底时显式回传 `solid_closure_fallback=true`；补全 `MateEntityKind` 枚举；修正 `cad_doctor.py` D4 诊断措辞。
  - **Assembly mate 锚点解析按单次编译期缓存**：`pycompiler` 按 `(component, faces|edges)` 缓存局部几何列表，减少多配合装配体的重复 COM 枚举（R24 实机 1 件固定 + 4 件浮动 + 6 条配合全部 `0.0°` / `0.0 mm` 零残差通过）。
- `v0.2.5` SW2024 深度逆向回归反馈闭环（`feature_map` + 惯性张量 + 防旧 EXE 体检 D8 + Capability Registry 补全）：
  - **修复 `analyze_model(feature_map)` 默认全树遍历失败**：`NoiseFeatureTypes` 补齐 `ConfigTableFolder` / `TableFolder` / `DesignTableFolder` / `FtrFolder` 等非几何文件夹，且 `BuildFeatureMap` 基线回滚遇到不可回滚头节点时自动前推至首个可回滚几何特征，解决 `ROLLBACK_FAILED before 'Tables'`。
  - **`analyze_model(mass_properties)` 补齐质量、密度与质心惯性张量**：在向后兼容原有 5 项（并将有效数字提升至 `G9`）的基础上，新增 `mass`、`density`、`Ixx`、`Iyy`、`Izz`、`Ixy`、`Ixz`、`Iyz` 与 `inertia_frame=center_of_mass_aligned`。
  - **`cad_doctor.py` 新增 D8 客户端 EXE 覆盖体检**：自动扫描 WorkBuddy / Cursor / Claude MCP 配置中的 `EXECUTION_EXE_PATH`，若指向非 `bin/Release` 的旧 Debug/过期 EXE 则告警，堵住「ZIP 升级假成功」陷阱。
  - **Capability Registry 补全与版本自证**：`get_capability_registry` 新增 `mcp_version` 字段并补齐 `shell_feature` / `extrude_up_to_body` / `combine_boolean` / `thin_revolve` 四个已实机验证条目。
- `v0.2.6` 10 份真实机构建模规范首波能力补齐（拉伸拔模/双方向/反侧切除 + 草图防捕捉与三点弧 + 面类型统计 + 钣金宽度）：
  - **`extrude_feature` & IR `extrude` 补齐原生三大开关**：新增 `flip_side_to_cut`（切除轮廓外侧）、`draft_angle_deg` + `draft_outward`（原生拔模，IR 沿用弧度并在 lowering 转换为角度）、`depth2`（非对称双方向拉伸），覆盖全部 `FeatureExtrusion3` / `FeatureCut4` / 薄壁路径。
  - **草图防自动捕捉与 2D `arc_3point`**：`add_sketch_entity` / `add_sketch_entities` 统一在 `AddToDB=true` + `DisplayWhenAdded=false` 括号内执行并在 `finally` 恢复，新增 `arc_3point`（`x1,y1,xm,ym,x2,y2` 经由 `Create3PointArc`）彻底消除 180° 半圆与 >180° 优弧翻转歧义。
  - **`analyze_model(geometry)` 新增 `face_type_census`**：按 `plane / cylinder / cone / torus / sphere / bspline / other` 输出各类型面数量与总面积 JSON，单次调用即可捕获“体积相近但拓扑/面类型错误”的静默建模问题。
  - **`sheet_metal_feature(base_flange)` 新增显式 `width` 与 `mid_plane`**：支持开轮廓钣金基体法兰一步指定拉伸宽度与对称选项，消除 SolidWorks 默认 1 mm 宽度陷阱。
- `v0.2.7` 第二波建模能力补齐（扫掠切除 + 槽口/闭合样条 + 装配扩展配合 + 角度基准面 + 阵列跳过实例 + 异形孔向导）：
  - **扫掠切除（`extrude_feature(feature_type="sweep", operation="cut")`）**：新增 `InsertCutSwept5` 扫掠切除路径，支持轮廓+路径、引导线与原生圆形轮廓（`circular_diameter`），覆盖螺旋螺纹槽与曲面凹槽切除，已同步 IR `sweep`。
  - **2D 直槽口 / 圆弧槽口原语与闭合 NURBS 样条**：`add_sketch_entity` / `add_sketch_entities` 及 IR `sketch` 新增 `slot` / `slot_arc`（`CreateSketchSlot`）与 `spline(closed=True)`（`CreateSpline3`）。
  - **装配扩展配合（`add_mate`）**：新增 `gear`（齿轮配合 `gear_ratio_num/den`）、`lock_rotation`（同心锁旋转）、`value_min`/`value_max`（限位距离与限位角度）以及 `for_positioning_only`。
  - **角度参考基准面与阵列跳过实例**：`add_reference_geometry(type="plane")` 新增 `axis_name` + `angle_deg`（过轴角度基准面）；`create_pattern(linear/circular)` 新增 `skip_instances`（1-based 跳过实例列表）。
  - **新增 `create_hole_wizard`（第 72 个 MCP 工具）**：封装 `IFeatureManager.HoleWizard5`，支持 ISO / ANSI Metric / DIN / GB 标准的螺纹孔（`tap`）、沉头孔（`counterbore`）、锥形沉头孔（`countersink`）与钻孔（`hole`）。
- `v0.2.8` 钣金专项升级 + 实战高频优化（多边折边 + 褶边 + 不合并多实体 + 曲线驱动阵列 + 边类型/批量变换）：
  - **钣金 `edge_flange` 全面升级**：支持 `edge_indices`（一次选多条边自动斜接折边，如配电箱四边围壁）、显式 `bend_radius`、`bend_position`（`material_inside` / `material_outside` / `bend_outside` / `centerline` / `bend_sharp` / `bend_tangent`）、`gap_distance`（角部间隙）、`flip` 以及自定义释放槽（`relief_type` / `relief_ratio` / `use_default_relief`）。
  - **新增钣金 `hem`（褶边 / 180° 卷边）**：对接原生 `IFeatureManager.InsertSheetMetalHem2`，支持 `edge_indices` 多边斜接与 4 种褶边类型（`closed` 闭合 / `open` 开放 / `tear_drop` 撕裂形 / `rolled` 滚压）、`flange_length`、`gap_distance`、`angle`、`bend_radius`、`miter_gap` 与 `flip`。
  - **`extrude_feature(boss)` 支持 `merge_result=False`**：透传至 `FeatureExtrusion3` / `FeatureExtrusionThin2`，解锁焊件框架与布尔工具体等多实体建模。
  - **新增曲线驱动阵列 `create_pattern(pattern_type="curve")`**：封装 `ICurveDrivenPatternFeatureData`，支持沿草图/曲线路径等分或等距阵列、`tangent_to_curve`、`offset_curve`、`flip` 与 `skip_instances`。
  - **`analyze_model(edges)` 与 `analyze_assembly(edges)` 单次 COM 调用补齐 `kind` 与 `radius`**：直接读取 `GetCurveParams3().CurveType`（`swCurveTypes_e`），为每条边输出 `kind: line|circle|arc|ellipse|spline|other`，整圆边附带 `radius`。
  - **`insert_components` 批量插入直接支持 13 元 `transform` 数组**：除既有 `transform_json` 字符串外，直接接受对象内自然 JSON 数组 `transform: [r00..r22, tx, ty, tz, 1.0]`，一次 `AddComponents3` 批量到位并校验读回（19 实例整装从 113.4 s 降至 15.7 s，提速 7.2×）。
- `v0.2.9` 钣金长度基准精细化 + 曲面剪裁 + 移动/复制实体：
  - **钣金 `edge_flange` 新增 `length_type`**：支持 `outer_virtual_sharp`（外虚拟尖角）、`inner_virtual_sharp`（内虚拟尖角）与 `tangent_bend`（折弯切线），直连 `IEdgeFlangeFeatureData.OffsetDimType`（`swFlangeDimTypes_e`），精确控制折边成形高度。
  - **新增原生曲面剪裁 `surface_finish_feature(operation="trim")`**：封装 `PreTrimSurface` + `PostTrimSurface`，支持标准剪裁（曲面/草图/基准面作剪裁工具）与相互剪裁（`mutual=True`），通过 `pick_points` 或 `face_indices` 选择保留或移除区域并可选自动缝合。
  - **新增移动/复制实体 `surface_finish_feature(operation="move_copy_body")`**：封装 `InsertMoveCopyBody2`，支持实体与曲面体的三维平移、绕指定原点三轴旋转以及多份复制（`copy=True` + `num_copies`）。
- `v0.2.10` 自由曲面实战打磨（曲面体读回 + 嵌套岛屿剪裁裁决 + 曲面面统计）：
  - **`analyze_model(bodies)` 新增 `surface_bodies` 与 `surface_body_count`**：同时枚举实体与曲面体（含名称、面数、棱数、顶点数与精确表面积），曲面剪裁/加厚/缝合不再需要猜测曲面体名。
  - **`analyze_model(geometry)` 混合体新增 `surface_face_type_census`**：当零件同时存在实体与曲面体时，额外输出曲面体的分类型面积统计，直接校核扭转放样曲面面积。
  - **`surface_finish_feature(operation="trim")` 嵌套岛屿剪裁增强**：对包围盒重叠的嵌套分割片（内岛 vs 外环）按最小面积裁决，并补齐 `IFace2` 选择兜底。
- `v0.3.0` Feature Graph IR（`pycompiler`）与 `save_analysis` 逆向读取器全量对齐里程碑：
  - **逆向特征提取器全量补齐（`SolidWorksService.Analyze.cs`）**：新增 `TryReadHem`（褶边类型/位置/长度/间隙/角度/半径/边集合）、`TryReadCurvePattern`（曲线路径/种子/数量/间距/跳过实例）、`TryReadSurfaceTrim`（剪裁工具）、`TryReadMoveCopyBody`（平移/旋转原点/复制数/体名）；升级 `TryReadEdgeFlange`（补齐 `length` / `length_type` / `flip`）与 `ReadExtrude`（补齐 `merge_result` / `flip_side_to_cut` / `draft_angle` / `draft_outward` / `depth2`）。
  - **Feature Graph IR & `pycompiler` 同步升级**：新增 4 个 IR 节点（`hem`、`curve_pattern`、`trim_surface`、`move_copy_body`）与 3 组受契约门禁保护的词表（`hem_types`、`edge_flange_length_types`、`trim_modes`），同步升级 `edge_flange`（多边 `edges` + `length_type` + `gap` + `radius` + `position` + `flip`）与 `extrude`（`merge_result=false`），`feature-graph.schema.json` ↔ `ir_schema.py` ↔ `lowering.py` ↔ `compiler.py` 全栈对齐。

- `v0.3.1` 逆向精度修复：曲线边（开圆弧/半圆/整圆/样条/椭圆）改用真弧上中点消除同心弧歧义；`FeatureRevolve2` 接入 `ReverseDir`（IR `revolve.reversed`）；新增 `TryReadChamfer`（含 `GetIsFlipped`）；`resolver.py` 支持 `{near, length, kind}` 边锚点消歧。
- `v0.3.2` 逆向稳健性增强：`extrude_feature`（boss/cut）与 IR `extrude` 新增 `region_indices` 及自相切/多轮廓草图 `ISketchRegion::Select2("all")` 自动兜底；`add_edge_feature` 回执新增 `created_faces`；`edges` 与 `feature_map` 统一使用单次 `IEdge.Evaluate2`；`save_analysis` 默认草图精度升至 `precision=9`、覆写前备份 `.bak_prev`、失败保留 `partial_nodes`；IR `sketch` 兼容 `ref.frame`，失败摘要附带 `last_completed`。
- `v0.3.3` SW2026 双机验收闭环修复：
  - **离线契约门禁全绿**：`tool-schemas.json` 补齐 `extrude_feature.region_indices`，`feature-graph.schema.json` `surface_loft` 切向说明补齐 `'default'`，`README.md` 同步至 `v0.3.3`，`test_schema_contract.py` 纳入必跑发布门禁。
  - **修复装配配合实体类型误报（`SolidWorksService.Assembly.cs`）**：将 `me.ReferenceType2`（返回 `swSelectType_e` 导致所有面均报 `circle`）修正为 `IFace2` 曲面类型核验 + `me.ReferenceType`（`swMateEntity2ReferenceType_e`），平面/圆柱面/圆锥面/球面在 SW2024 与 SW2026 均精确回读。
  - **修复曲面缝合参数回读不一致（`SolidWorksService.Surface.cs`）**：`InsertSewRefSurface` 后同步校验并写回 `ISurfaceKnitFeatureData`（`UseTryToFormSolid` / `UseMergeEntities` / `UseGapFilters` / `KnitTolerance`）。
  - **修复 `hole` 在 `box(front)` / `box(right)` 上 `selector:"top"` 错向打孔（`compiler.py` / `resolver.py`）**：按父级 `box` 的基准面法向（`front→+Z`、`right→+X`、`top→+Y`）解析顶面。
  - **规范化 Release 执行层 ZIP 结构**：恢复 `execution/` 目录前缀并排除 `execution.log` / `*.pdb` / `SolidWorks.Interop.*.dll`；升级前请先停止正在运行的 `MCP_Solidworks_Mechdog.exe`。

- `v0.3.4` Schema 契约补全 + `server_info` + 曲线原始类型码：
  - **`feature-graph.schema.json` + `ir_schema.py` 补全**：正式登记并校验 `extrude.region_indices`、`extrude.merge_result` 以及 `fillet`/`chamfer` 边锚的 `{near, length?, kind?}` 组合消歧字段，消除“能用但查不到”。
  - **新增只读 `server_info` 工具（73 工具）**：对齐 CREO/CATIA 版 MechDog，一次返回 `version` / `tool_count` / `execution_server_up` / `com_attached` / `sw_version` / `state_version` / `active_document`。
  - **`analyze_model(edges)` 补齐未知曲线码**：当 `edges[].kind == "other"` 时附带原始 `curve_type`（`swCurveTypes_e` 整数码）。

- `v0.3.5` SW2026 验收细节打磨：
  - **`/health` 与 `server_info` 补齐 `swVersion`**：执行层 `/health` 在已附着 COM 时直接返回 `swVersion`（保持纯只读、绝不冷启动 SolidWorks），`server_info()` 立即可读版本。
  - **`resolver.py` `edges[].length` 双语义兼容**：同时匹配弦长（`feature_map.consumed_edges[].len`）与真实弧长/周长（`analyze_model("edges")[].length`）。
  - **`TryReadChamfer` 新增 `edge_count` & `analyze_model(sketch)` 新增 `region_count`**：直观区分“实际被倒角边数”与 `feature_map.consumed_edges`（含邻边修剪消耗），并提前回显草图 `ISketchRegion` 数量。
  - **`knit_surface` 显式回显 `requested_knit_tolerance` / `effective_knit_tolerance`**：当 SolidWorks 内部钳制容差时（如 `gap_control=false` 钳制至 `2e-6`）结果透明可对账。
- `v0.3.6` Phase 5A 多文档会话安全、同名异目录比对与验证器去假 FAIL（74 工具）：
  - **多文档防呆与生命周期治理**：新增只读工具 `list_documents`；`save_document`、`close_document`、`analyze_model`、`analyze_assembly` 新增可选 `document` 参数（按标题或完整路径精确定位，杜绝后台窗口漂移存错盘或来回切换）；`open_new_part` / `open_new_assembly` 新增 `close_previous=True`（仅安全关闭前序未保存临时文档）；`analyze_assembly` 新增 `geometry` 模式返回装配级包围盒。
  - **`insert_components` 失败自动回滚与跨语言默认配置兼容**：读回或固定状态校验失败时自动删除本次插入实例并返回 `rolled_back` / `inserted_names`；`Default` / `默认` / `По умолчанию` 跨语言默认配置自动等价识别。
  - **启动诊断透传与 `cad_doctor` 升级**：`ensure_ready` 失败改抛 `ToolError` 完整透传真实 `launch_error`；`cad_doctor.py` 修复中文路径 `UnicodeDecodeError`、D6 增加 COM ROT 可附加探测、D8 扩展覆盖 Claude Desktop / Codex / `EXECUTION_BASE_URL` / 畸形 JSON 告警。
  - **同名异目录 `compare_parts` + 验证器/装配比对/注册表对齐**：`compare_parts` 与 `compare_assemblies` 支持不同目录下同名文件的安全顺序开-测-关比对（仍严格拒绝同路径 `SAME_DOCUMENT`）；`compare_assemblies` 同名多实例改用位姿最近邻配对、支持 `name_map_json`（如 `{"strip_prefix":"R1_"}`）并在集合不一致时输出 `transforms=SKIPPED`；`validate_part_reconstruction` 兼容中英俄默认配置并过滤 `AnnotationViewFeat` 等模板非几何特征；`get_capability_registry` 拆分 `curve_pattern` 为 `exposed/verified`。
- `v0.3.7` Phase 5B 边特征精细控制与逆向提取保真度升级：
  - **圆角相切传播控制与选边预检**：`add_edge_feature` 与 IR `fillet` 新增 `propagate_tangent`（默认 `true`，设 `false` 关闭 `swFeatureFilletPropagate` 防止圆角沿整周相切链传播到窄台阶）；新增只读 `resolve_only=True` 模式先解析回报命中边而不建特征；创建失败时附带已选边紧凑摘要。
  - **倒角落面反转 + 圆边选择器 + 整圆锚点增强**：`distance_angle` 倒角支持 `chamfer_flip=True` 后写 `IChamferFeatureData2.SetIsFlipped(true)`；`edge_conditions_json` 新增圆边 `center`/`center_tol`/`radius`/`radius_tol` 与圆轴 `axis`；`analyze_model(edges)` 整圆边附带 `center`/`axis`；`resolver.py` 支持整圆对径/圆周点兜底匹配并在未命中时输出最近 3 条边详情。
  - **逆向提取缺口补齐**：`ICE`（Instant3D）特征通过 `IExtrudeFeatureData2.IsBossFeature()` 精确还原 `Boss`/`Cut`（`raw_type`/`effective_type`/`operation`/`is_merge`）；草图 2 点贝塞尔样条自动沿 `ICurve` 均匀采样 9 点（附 `points_count`/`sampled`/`is_degenerate_2pt`）；拉伸全栈补齐 `up_to_next` 与 `through_all_both`（解开 `end_9`）并输出 `end_native{code, name}`；`thin_ir_mapper` 未知端条件明确报 `UNSUPPORTED_END_CONDITION` 且失败恒定落盘 `partial_nodes`。
- `v0.4.0` Phase 6 高频原语收官与复杂特征扩展里程碑（**76 工具**）：
  - **钣金原语收官（`sheet_metal_feature` + 逆向提取器）**：新增 `miter_flange`（斜接法兰 `InsertSheetMetalMiterFlange`）、`closed_corner`（闭合角 `InsertSheetMetalClosedCorner` + `IClosedCornerFeatureData`）与 `convert_to_sheet_metal`（实体转钣金 `InsertConvertToSheetMetal2`），并同步 `TryReadMiterFlange` / `TryReadClosedCorner` / `TryReadConvertToSheetMetal`。
  - **装配体零部件阵列创建（新增工具 `create_component_pattern`）**：封装 `swFmLocalLPattern`（线性双方向）与 `swFmLocalCirPattern`（圆周）零部件阵列，支持 `skip_instances`，同步更新 `get_capability_registry` `component_pattern` 为 `exposed`。
  - **实体分割（`surface_finish_feature(operation="split_body")` + `TryReadSplitBody`）**：封装 `PreSplitBody2` + `PostSplitBody2`，支持基准面/草图/曲面体作分割工具与可选消耗切除体。
  - **复杂特征 IR 与运维增强**：`revolve`（C# + IR + lowering）新增 `revolve_type: one_direction|mid_plane|two_direction` 与 `angle2`；`sweep`（C# + IR + lowering）新增薄壁扫掠 `thin` / `thin_thickness` / `thin_type`；新增单特征删除工具 `delete_feature`；`mirror` 新增 `plane_face_index` 平面面镜像与 `geometry_pattern=true` 失败建议；`set_part_material` 新增 `density_override`（kg/m³ 直接覆写密度，无材料库也能对齐质量与惯性）。
- `v0.4.1` SW2025 批量建模实战反馈专项收口：
  - **`sketch.frame` 缺失告警与逆向严格模式**：`pycompiler` 对偏移/面草图缺 `frame` 输出显式 `warnings`（不再完全静默）；在图顶层声明 `"source_mode": "reverse"` 或 `"require_sketch_frame": true`（或调用 `validate(graph, require_sketch_frame=True)`）时对缺失 `frame` 的草图直接 fail-closed 报错 `MISSING_SKETCH_FRAME`。
  - **编译所属文档回显 + 漂移检测 + 节点耗时**：`CompileResult` 与 `submit_feature_graph`/`rebuild_from_ir` 回显 `document=<title>`、`elapsed=<t>s` 及每节点 `elapsed_s`；若编译期间活动文档漂移自动追加告警。
  - **`submit_feature_graph` / `rebuild_from_ir` 透传 `close_previous=True`**：批量 IR 建模可自动关闭前序未保存临时文档，避免 15+ 文档累积导致 COM 不稳定。
  - **切除失败包围盒相交诊断（`SolidWorksService.Features.cs`）**：`EXTRUSION_FAILED`（cut）自动附带 `part_bbox`、`sketch_bbox` 与 `bbox_overlaps_part=true|false`，直观定位极薄/偏移面轮廓是否未与实体相交。
  - **运行约束与 IR 定位明文化**：明确声明执行层为**单客户端串行设计**（不支持多客户端并发操作同一 SolidWorks）；`operation_id` 幂等缓存为 `MCP_Solidworks_Mechdog.exe` **进程内内存字典**（直连 `/api/tool/execute` 时务必每次生成 `UUIDv4`）；Feature Graph IR 草图默认面向**精确几何复刻（冻结坐标）**，参数化尺寸/约束请配合 `add_dimension` / `add_sketch_constraint` / `modify_dimension`。
- `v0.4.2` A 组高 ROI 逆向与诊断补齐（**77 工具**）：
  - **IR `up_to_surface` 圆柱面锚点与逃生口（`resolver.py`）**：`resolve_face_by_anchor` 新增 `kind="cylinder"`（含圆柱面隐式兜底）与非平面 `face_index` 逃生口；多面歧义 `REFERENCE_AMBIGUOUS` 显式回传 `candidate_face_indices=[...]`。
  - **`add_mate` 求解状态语义化（`SolidWorksService.Assembly.cs`）**：回执新增 `created=true|false` 与 `solver_status=ok|overdefined|incorrect_selections|incorrect_mate_type|warning_or_alignment|code_N`，区分“配合未创建”与“已创建但过定义/警告”。
  - **`compare_parts` 惯性张量比对 & `compare_assemblies` Top-5 超差清单**：`compare_parts` 自动比较质心惯性张量并输出 `inertia: max_diag=...% max_prod=... kg*m^2`；`compare_assemblies` 输出最多 5 个超差实例 `mismatch_top: ...`。
  - **`analyze_model(feature_map)` `consumed_edges[]` 几何类型丰富**：每条消耗边补充 `kind`（`line`/`circle`/`arc`/`ellipse`/`spline`/`other`）及圆弧/整圆的 `radius`/`center`。
  - **新增 `delete_sketch_entity`（第 77 工具）+ 浅弧拟合残差告警**：支持按 `entity_index` 单删或 `clear_all=True` 清空当前草图图元；`Create3PointArc` 读回拟合圆弧偏差 `> 1e-5 m` 时在响应 `warning` 中显式告警。
  - **`insert_components` 本地文件模式 & `save_analysis` 自动退草图**：`insert_components` 新增 `components_file` 读取本地 JSON 清单并逐项校验字段；`save_analysis` 新增 `auto_exit_sketch=True` 避免草图编辑态阻塞质量读取。
- `v0.4.3` 边特征坐标批选重构与失败/比对诊断增强（77 工具）：
  - **`edges_json` 彻底脱离 `SelectByID2` 相机射线拾取（`SolidWorksService.Features.cs`）**：改为遍历实体 `allEdges` 做 3D 几何最近点匹配（`IEdge.GetClosestPointOn` + 曲线参数兜底）→ `SelectEdgeWithMark`，消除视角遮挡与重复命中导致的 3/22 漏选；`resolve_only=True` 输出逐点 `anchor_matches[]`，未命中或重复命中时返回精确的 `anchor[i]` 诊断。
  - **`add_edge_feature` 失败诊断附 `min_edge_length`**：`FEATURE_CREATION_FAILED` 在所有已选边上扫描并回传 `min_edge_length=<val>m(edge=<i>)`，零副作用快速定位整周圆角链上的窄台阶瓶颈边。
  - **`compare_parts(detail="faces")` 补充 `unmatched_area_ratio`**：保留严格 `verified_criteria` 判据不变，在面差异行末输出未配对面面积占比，直观区分“纯面拆分差异”与“真实特征缺失”。
- `v0.5.0` Track B1 表达能力扩展 + B4-1/B4-2 实机根治里程碑（77 工具，SW2024 SP4 实机复验 PASS）：
  - **B1-1 `revolve` 外部基准轴 + `merge_result`（C# + IR + `pycompiler`）**：`extrude_feature(feature_type="revolve")` 新增 `axis_name`（Mark=4 选外部基准轴，不再强绑定草图内构造线）与 `merge_result`；IR `revolve` 支持 `axis_ref`（轴名、`"X"/"Y"/"Z"` 或 `{datums:[d1,d2]}`）。
  - **B1-2 `linear_pattern` / `circular_pattern` 多实体阵列（`bodies_json` / IR `bodies`）**：支持按 0-based 实体索引或实体名以 `Mark=256` 阵列多实体（适配 `merge_result=false` 多实体零件）。
  - **B1-3 `shell.remove_faces` 几何面锚点选择器（`pycompiler` + `ir_schema.py`）**：`remove_faces[]` 在兼容整数 `face_index` 的同时支持几何面锚点 `{near:[x,y,z], kind?, radius?}`，经 `resolve_face_by_anchor` 实时解析。
  - **B4-1 根治面草图切除削平前序凸台 + `ReadExtrude` 基体拉伸误报（SW2024 SP4 实机验证 `零件5.SLDPRT` `1-14-28-16` EXACT PASS）**：将 `cut` 的 `allowDirectionRecovery`（`!dir` 方向重试）提前到 `ISketchRegion("all")` 之前，防止面草图 `GetSketchRegions()` 将邻接凸台底圆纳入并沿外向削平；修复 `ReadExtrude` 对首个基体拉伸（`type="Extrusion"`，`IsBossFeature()==false`）误报 `operation="cut"` 的缺陷。
  - **B4-2 `EnsureReady` 冷启动无 ROT 僵死实例自动恢复**：冷启动 `CreateInstance` 后若 45s 内未见 ROT，先直连 RCW 探测；若仍无响应且为本次自启的无窗口僵死进程，自动清理该进程并单次干净重拉（绝不触碰用户既有 `SLDWORKS.exe`）。
- `v0.5.1` Track B2 嵌套子装配（`children > 0`）递归 IR 重建（77 工具，SW2024 SP4 实机 `ROVER` 嵌套子装配验证 PASS）：
  - **IR `component` 节点原生支持嵌套子装配**：除既有 `source`（支持 `.SLDPRT` 与既有 `.SLDASM`）外，新增 `subassembly_graph`（内联子装配 IR）与 `subassembly_artifact`（子装配 `.analysis.json` 路径）及可选 `save_as`，突破 `children > 0` 限制。
  - **自底向上递归编译 + 内容哈希去重缓存（`compiler.py`）**：同一次编译内相同子装配仅构建保存一次（如 `scissor assem 1-1/-2` 复用同一已保存 `.SLDASM`），完成后自动切回父装配并按精确 13 元 `transform` 插入，支持任意多层嵌套（上限 8 层防循环）。
  - **`analyze_assembly(components)` 补齐 `is_subassembly: true`**：明确标识 `children > 0` 的子装配节点。
- `v0.5.2` Track B3 超大件（600–760 面）分片读取防 120s 假死 & 节点级 Checkpoint 断点续跑（77 工具，SW2024 SP4 实机 `Excavator`/`wheel03` 验证 PASS）：
  - **`analyze_model(features/faces/edges)` 分片读取（`offset` / `limit`）**：在 C# 遍历阶段跳过窗口外高开销 COM 查询，返回 `total_features` / `total_face_count` / `total_edge_count`、`offset`、`limit`、`has_more`，消除 600–760 面大件单次读超时。
  - **`submit_feature_graph` / `rebuild_from_ir` 节点级 Checkpoint + 断点续跑（`checkpoint_path` / `resume`）**：每完成一个节点原子落盘 `{graph_sha256, active_document, completed_nodes, node_features, last_completed_id, state_version}`；中途断连或失败后返回 `checkpoint=... | resume_from_node=...`，配合 `resume=True` 校验图哈希后在原文档从断点继续执行（自动保持 `fresh_document=False`）。
- `v0.5.3` 装配体大件稳健性、递归子装配分析、COM 崩溃自动重连与断点自动续跑（77 工具）：
  - **`analyze_assembly` 递归子树 + 分页**：`components` 新增 `include_children=True` 递归展开 `children_tree[]`；`components` / `mates` 支持 `offset` / `limit` 分页防大装配体超时。
  - **`save_analysis` 递归子装配 + 惯性张量 + 容错与原因标记**：`.SLDASM` 新增 `recursive=True` 递归生成子装配 artifact；大/轻化装配体 `mass_properties` 失败时优雅降级为 `null` + `notes` 不再阻断落盘；零件/装配体 `mass_properties` 持久化惯性张量 `Ixx..Iyz` / 质量 / 密度；普通拉伸件 `ir=null` 时在 `notes` 记录机器可读 `AUTO_IR_NOT_ELIGIBLE`。
  - **COM 断连自愈 + Checkpoint 自动重连续跑**：`EnsureConnected()` 每次探活 `_solidWorks.RevisionNumber()`，检测 `RPC 0x800706BE` 死代理后自动经 ROT 重连无需重启执行层；`_run_graph` 带 `checkpoint_path` 遇 COM/传输断连时自动单次 `_ensure_ready()` + `resume=True` 无感续跑。
  - **`compare_parts(detail="faces")` 曲面配对增强**：对 `torus`/`sphere`/`cone` 放宽 UV 代表点偏移（点距 `≤ 2 mm` 且面积差 `≤ 1%`），消除相同圆环面/球面的假 `MISSING/EXTRA`。
- `v0.5.4` 旋转矩阵自动正交归一化、列优先转置、草图实测坐标系回显与失败自动清理（77 工具）：
  - **装配变换 Gram-Schmidt 自动正交归一化（`SolidWorksService.AssemblyWrite.cs`）**：校验 3×3 旋转块接近正交（拒绝畸变/剪切矩阵）后自动执行 Gram-Schmidt 正交归一化并以此作 readback 比对，彻底消除 4 位小数 TXT 旋转矩阵触发 `TRANSFORM_READBACK_MISMATCH`。
  - **IR `component` 新增 `rotation_order: "row_major" | "column_major"`**：传入 `"column_major"` 自动按 `[0,3,6,1,4,7,2,5,8]` 转置，直接兼容 TXT 8.4 / `Transform2.ArrayData` 列优先矩阵。
  - **偏移/面草图缺 `frame` 告警附带 `measured_frame` 与翻转标示**：在 warning 中直接回显 SolidWorks 实测 `{origin, xdir, ydir}` 并在轴向翻转时标出 `axis_flipped=true!`；`mid_plane` 收到 `reversed: true` 时显式输出 warning。
  - **`submit_feature_graph` / `rebuild_from_ir` 新增 `discard_on_failure=True`**：`fresh_document=True` 且中途失败时自动关闭丢弃未保存半成品文档，避免后续批量插入产生命名污染。
- `v0.5.5` 契约/Recipe 全面对齐与多机一键安全升级（纯契约/文档/脚本发布，零 C# 改动，沿用 `v0.5.4` 验证执行层 EXE）：
  - **`feature-graph.schema.json` 全量同步 `v0.5.0`–`v0.5.4` 字段**：补齐顶层 `source_mode`/`require_sketch_frame`、`revolve.axis_ref`/`revolve_type`/`angle2`/`merge_result`、`linear_pattern`/`circular_pattern` 多实体 `bodies`、`shell.remove_faces` 几何面锚点，以及 `component` 的 `subassembly_graph`/`subassembly_artifact`/`save_as`/`rotation_order`。
  - **`cad-planner/recipe-usage.md`（`recipe://usage/*` & `get_recipe`）同步**：移除 `mapping_assembly` 中过时的“子装配 `children` 属于 `VOCABULARY_GAP`”限制，更新为嵌套子装配递归重建、`rotation_order` 与 Gram-Schmidt 规范，并同步 `forward` 节 `v0.5.0`–`v0.5.4` 全能力与 `checkpoint_path`/`discard_on_failure` 实践。
  - **新增一键安全升级脚本 `scripts/upgrade_mechdog.ps1`**：自动停止旧进程 → 可选 `git pull --ff-only` → 下载目标/最新 GitHub Release ZIP + `SHA256SUMS.txt` → 强校验 ZIP 与解压后 `MCP_Solidworks_Mechdog.exe` SHA-256 → 清理残留 `SolidWorks.Interop.*.dll` → 运行 `scripts/cad_doctor.py` 自检（兼容 SW2024 / SW2025 / SW2026 与 Windows PowerShell 5.1）。
- `v0.5.6` SW2026 四份实测反馈专项修复与实机冒烟闭环（77 工具）：
  - **打通钣金三原语入口白名单（`SolidWorksService.SheetMetal.cs`）**：`sheet_metal_feature` 入口白名单补齐 `miter_flange`、`closed_corner`、`convert_to_sheet_metal`，解除 `v0.4.0` 发布以来被入口误拦的缺陷。
  - **修复 `split_body` `PostSplitBody2` 参数类型（`SolidWorksService.Surface.cs`）**：第一参数由误传的 `bool[]` 改为 `PreSplitBody2()` 返回的 `IBody2` 对象 `DispatchWrapper[]`，并配齐等长 `MathPoint` `Origins` 与 `SavePaths` 数组；同步 `tool-schemas.json` `surface_finish_feature.operation` 补齐 `split_body`。
  - **修复圆角失败回显弧边 `mid` 偏出弧外 + 动态失败提示与窄面估算（`SolidWorksService.Features.cs`）**：`DescribeEdgeCompact` 统一改用 `edge.GetCurveParams3()` + `edge.Evaluate2((uMin+uMax)/2, 0)`（与 `analyze_model(edges)` 完全一致）；`propagate_tangent=false` 时不再误建议开启该开关，并新增 `min_adjacent_face_width_est` 辅助识别局部窄面放不下。
  - **`compare_parts` 惯性密度归一化 + ICE 拓扑拆分提示（`server.py`）**：惯性行标注 `[informational]` 并输出 `density A=.. B=..`，密度不同时补充 `norm_max_diag=...% (density_ratio=...)`；`detail="faces"` 统计 `near_zero_area_faces` 并在仅因面拆分差异（`|dV|≤1%, |dA|≤1%, unmatched_area_ratio≤0.5%`）时附加 `geometry_equivalent=true(face_segmentation_only)`（保留严格 `verified_criteria` 不变）。
  - **IR `rectangle` 支持 `cx`/`cy` + `sweep` 薄壁契约同步 + `save_analysis` 默认自动退草图 + 升级脚本版本一致性门禁**：`rectangle` 原生支持可选 `cx`/`cy`；`feature-graph.schema.json` `sweep` 补齐 `thin`/`thin_type`/`thin_thickness`/`thin_thickness2`；`save_analysis(auto_exit_sketch)` 默认改为 `True`；`scripts/upgrade_mechdog.ps1` 增加 `VERSION` vs `$Tag` 混合版本强门禁（可用 `-AllowVersionMismatch` 显式覆盖）。
- `v0.5.7` 规范基准面偏移草图轴翻转自动补偿（纯 Python `pycompiler` 增量，零 C# 改动，沿用 `v0.5.6` 实机验证执行层 EXE）：
  - **自动补偿偏移基准面翻轴（`compiler.py`）**：当 `sketch.ref` 指定规范基准面与偏移量（`{"datum": "front"|"top"|"right", "offset": d}`）且省略 `frame`，而 SolidWorks 回传的 `measured_frame` 因吸附至反向实体面或负偏移发生翻轴（如 `front` 吸附 `-Z` 面导致 `xdir=[-1,0,0]`）时，编译器自动调用 `_sketch_frame_transform(canonical_datum_frame, measured_frame)` 统一补偿所有图元（line / arc / circle / rectangle / spline / ellipse，镜像自动翻转圆弧方向），并在节点日志写入结构化 `frame_compensation`（`code="SKETCH_AXIS_FLIPPED_COMPENSATED"`），彻底消除静默反侧过切。
  - **任意面锚点草图结构化告警**：无 `datum` 的 `ref.face` 草图缺 `frame` 且 `axis_flipped=true` 时，同步写入结构化 `rec["frame_warning"] = {"code": "SKETCH_AXIS_FLIPPED", "measured_frame": ...}`（`source_mode="reverse"` / `require_sketch_frame=true` 仍保持 fail-closed）。
- `v0.5.8` `closed_corner` 实机根治 + 官方 9 项 SolidWorks 真机冒烟门禁（77 工具，SW2024 SP4 实机 9/9 PASS）：
  - **修复 `closed_corner` 选面标记与特征类型回读（`SolidWorksService.SheetMetal.cs`）**：按 SolidWorks 官方 API 规范为延伸面/匹配面设置 `Mark=1` / `Mark=1073741824`（`0x40000000`，单面或回退 `Mark=1`），并兼容 `"ClosedCorner"` / `"CornerFeat"` / `"SMClosedCorner"` 特征类型名，彻底打通钣金三原语最后一块真机闭环（SW2024 SP4 实测创建 `闭合角1`）。
  - **新增官方真机冒烟门禁脚本 `scripts/live_smoke_suite.py`**：一键覆盖 `split_body`、钣金三原语（`convert_to_sheet_metal` / `miter_flange` / `closed_corner`）、弧边 `selected_edges[].mid` 对齐、`rectangle(cx,cy)` 外部轴旋转、偏移面翻轴自动补偿、分片读取 + `discard_on_failure`、以及 4 位小数旋转矩阵 Gram-Schmidt + 线性组件阵列共 9 项真机测试（支持 `--only` 与 `--json-out`），杜绝“离线 mock 绿但真机不可用”。
- `v0.5.9` `save_analysis` 大件自动分页、圆柱面锚点根治、`up_to_surface` 方向强制写回与 IR 面镜像（77 工具）：
  - **`save_analysis` 内部自动分页读取 `features`（`limit=25`）+ 结构化阶段报错（`server.py`）**：彻底解决 685–761 面大件（如 `Excavator` / `wheel03`）在 `save_analysis` 入口单次请求触发 120s 超时的问题；任一阶段失败均返回 `stage=... elapsed=...s`，不再裸报 `Error executing tool`。
  - **修复圆柱面 `face_anchor` 轴心字段误读（`resolver.py`）**：修正 `origin = f.get("origin") or f.get("point")`（原代码误先取柱面表面点 `point` 导致所有圆柱面锚点均报 `REFERENCE_UNRESOLVED`），并同步 `feature-graph.schema.json` `face_anchor` 的 `kind`/`radius`/`face_index` 契约。
  - **强制写回 `up_to_surface` 拉伸方向（`SolidWorksService.Features.cs`）**：针对草图被整圆柱面双向包围时的 `up_to_surface`，若 `FeatureExtrusion3` 忽略初始 `reverse`，自动经 `IExtrudeFeatureData2.ModifyDefinition` 强制写回 `ReverseDirection = reverse`。
  - **IR `mirror` 支持平面面镜像（`plane.face` → `plane_face_index`）**：`ir_schema.py` / `lowering.py` / `compiler.py` / `feature-graph.schema.json` 全面支持 `mirror.plane: {"face": <face_anchor>}`。
  - **`analyze_assembly(components)` 显式回显 `"rotation_order": "row_major"`**（`SolidWorksService.Assembly.cs`）。
- `v0.5.10` SW2026 装配插入激活态恢复、685 面大件 `geometry` 秒级防超时与升级脚本覆盖前门禁（77 工具）：
  - **修复 SW2026 `insert_component` / `insert_components` 切走活动文档（`SolidWorksService.AssemblyWrite.cs`）**：在 `AddComponents3` 之后及返回前显式 `_solidWorks.ActivateDoc3(asmTitle, ...)` 恢复装配体为活动文档，彻底修复 SW2026 下 `live_smoke_suite.py` T9 及「插入组件 → 装配分析 / 组件阵列 / 配合」链路断裂；T9 同步增加 `verify_state` `ASSEMBLY` 强断言。
  - **685+ 面大件 `analyze_model(geometry)` 秒级返回防 120s 超时（`SolidWorksService.Analyze.cs`）**：当零件面数 `> 300` 时，`geometry` 模式自动改用 `GetBodyBox()` 并跳过耗时的逐面 `face.GetArea()` 统计（回显 `face_type_census_skipped=large_part(faces=N)`，300 面以内保持完全兼容），使大件 `save_analysis` 在 `features` 分页之后的 `geometry` 阶段同样秒级通过。
  - **一键升级脚本 `VERSION` 门禁前置到覆盖之前（`scripts/upgrade_mechdog.ps1`）**：将 `VERSION` vs `$Tag` 一致性检查前移到 Step 5 解压复制之前，不匹配且未显式传 `-AllowVersionMismatch` 时直接 fail-closed，绝不触碰 `bin\Release`。
- `v0.5.11` 修复 `live_smoke_suite.py` T9 `verify_state` 断言格式 + `v0.5.10` 执行层 SW2024 SP4 实机复验全通过（纯脚本/测试发布，零 C# 改动，沿用 `v0.5.10` 实机验证执行层 EXE）：
  - 修正 `scripts/live_smoke_suite.py` T9 插入后活动文档断言为校验 `document=<装配体标题>`（原断言查字面量 `"ASSEMBLY"`，而 `verify_state` 格式化输出为 `document=装配体N`）；
  - 在管理员 SW2024 SP4（`32.4.0`）上实机验证 `T9` PASS 与 **330 面 / 660 边大件 `analyze_model(geometry)` 0.18s 秒级返回**（触发 `face_type_census_skipped=large_part(faces=330)`）。
- `v0.5.12` 支撑面聚合几何等价、同轴圆柱面锚点消歧、D8 Codex TOML 体检对齐与分页容错保留（纯 Python 发布，零 C# 改动，沿用 `v0.5.10` 验证执行层 EXE）：
  - **`compare_parts(detail="faces")` 支撑面聚合比对（`adapters/claude/server.py`）**：对 1:N 细碎分割面（如 ICE 导入体把单个圆柱切成多段扇区），按支撑面 `(normal, d)` / `(axis, origin_perp, radius)` 聚合面积并输出 `agg_area_diff=...% segmented_groups=N`，当 `|dV|≤1%、|dA|≤1%` 且聚合净差 `≤ 0.5%` 时准确触发 `geometry_equivalent=true(face_segmentation_only)`（严格 `verified_criteria` 判据保持不变）。
  - **圆柱面 `face_anchor` 同轴对称面代表点消歧（`compiler/solidworks/pycompiler/resolver.py`）**：多个同轴同半径圆柱面同时命中时，按 `near` 到各候选面代表点 `point` 的 3D 距离自动择优（差值 `> 0.1 mm` 时选唯一最近面并记录 `disambiguated_by="nearest_point"`，仅真正等距时仍 fail-closed）。
  - **`scripts/cad_doctor.py` D8 对齐 Codex `config.toml`**：路径由 `~/.codex/mcp.json` 对齐为 `~/.codex/config.toml`（与 `register_mcp.py` 一致）并支持 `tomllib` 解析 `[mcp_servers.*]`。
  - **`save_analysis` 分页部分失败保留已合并特征**：第 2 页起若 JSON 解析失败，保留前序已合并的 `merged_features` / `merged_equations`，仅把失败页存入 `raw_failed_page` 并在 `notes` 记录偏移量。
- `v0.5.13` 大件分页深水区提速、边长零成本补齐、自由曲面聚合防误报、Py3.9 TOML 兼容与窄面估算钳位（77 工具）：
  - **`save_analysis` 大件特征分页调优 + 方程式免重复读取 + 机器可读部分失败标记（`server.py` / `SolidWorksService.Analyze.cs`）**：`page_limit` 由 `25` 降为 `8` 以消除 ICE/大阵列页单次 119s 边界超时；C# `BuildFeatureTreeAnalysis` 在 `offset > 0` 时跳过重复 `ReadEquations`；后页解析失败时在 `features` 落盘 `partial: true`、`failed_offsets` 并在返回串显式回显 `PARTIAL_FEATURES=true`。
  - **装配体 `save_analysis` `mates` 自动分页（`server.py`）**：`_save_assembly_analysis` 改为 `limit=25` 自动循环拉取 `analyze_assembly(mates)`，避免 180+ 配合大装配体单次超时。
  - **`analyze_model(edges)` 零额外 COM 补齐 `line`/`arc` `length` + `resolver.py` 边表缓存**：直线直接复用已算 `chord`，圆弧由 `(start, mid, end)` 三点几何解析计算弧长（0 额外 COM 调用）；`resolver._analyze_payload` 按 `(port, state_version)` 缓存完整 `edges` 载荷，避免同一状态多次遍历 800+ 边。
  - **`compare_parts(detail="faces")` 自由曲面聚合防假等价（`server.py`）**：`_support_key` 对 `bspline`/`torus`/`sphere`/`cone`/`other` 不再粗聚合到单一 `(kind,)` 桶，改按量化 `(kind, point, area)` 区分，杜绝不同自由曲面面积相互抵消触发误判。
  - **`scripts/cad_doctor.py` D8 兼容 Python 3.9/3.10 TOML**：新增 `_load_toml`（`tomllib` → `tomli` → 内置纯 Python 解析器），Python 3.9/3.10 环境下体检 `~/.codex/config.toml` 不再报 `No module named 'tomllib'`。
  - **`DescribeEdgeCompact` `min_adj_face_width_est` 包围盒钳位（`SolidWorksService.Features.cs`）**：将 `area / edge_length` 钳位至邻接面 `face.GetBox()` 最小非零跨度，杜绝 1.5 mm 短弧邻接大平面时估算出超过零件总尺寸的失真宽度。
- `v0.6.0` Wave 2 深水区升级：现代圆角引擎回退、面环批量选边、IR 声明式条件圆角/倒角、受控几何吸附与 `feature_map` 分页（77 工具）：
  - **`add_edge_feature(fillet)` 现代 `CreateDefinition(swFmFillet)` 自动回退（`SolidWorksService.Features.cs`）**：当传统 `FeatureFillet3` 在混合边（圆边 + 直线/弧边）多边集上返回 `null` 时，自动重选边并走现代 `ISimpleFilletFeatureData2` + `CreateFeature` 路径。
  - **`edge_conditions_json` 新增面边界整环选择（`face_index` + `loop: "outer"|"inner"|"all"`）与 `kind: "arc"`**：支持一行条件直接选中指定面的整条外轮廓环或内孔环（并可叠加 `kind`/`min_length`/`axis`/`near` 过滤）；同步修正 `near` 距离对圆弧/曲线使用真曲线中点 `IEdge.Evaluate2`。
  - **IR `fillet` / `chamfer` 原生支持 `edge_conditions`（含 `face` 面锚点自动解析）与 `select_all_edges`**：阵列后 240 条实例边或整圈外轮廓环可由单条 IR 节点声明式表达，无需枚举上百个坐标且跳过全量 `analyze_model(edges)` 读取。
  - **`resolve_edges_by_anchor` 受控几何吸附（`resolver.py`）**：仅当边锚点显式提供 `snap_tol` 与几何判别属性（`kind`/`length`/`radius`）且常规 `0.1 mm` 球未命中时，在 `snap_tol` 内按几何一致性吸附唯一等价边并记录 `disambiguated_by="geometric_snap"`（未提供仍严格 fail-closed）。
  - **`analyze_model(feature_map)` 支持 `offset` / `limit` 分页（`SolidWorksService.Analyze.cs`）**：800+ 面大件可按窗口分批回滚提取 `feature_map`，返回 `total_features`/`offset`/`limit`/`has_more`，避免单次 30 分钟超时阻塞；`save_analysis` 在跳过面类型统计时同步标注 `face_type_census_pending=true`。
- `v0.7.0` Phase 7 大件底层性能、非阻塞 `/health` 忙碌态自报与多文档防膨胀（77 工具）：
  - **非阻塞 `GET /health` + 忙碌态自报（`StaExecutor.cs` / `ToolController.cs`）**：`StaExecutor` 追踪当前活动工具名、已耗时与队列深度；STA 线程执行长耗时 CAD 操作期间，`GET /health` 不再排队卡死，直接毫秒级返回 `busy=true`、`busy_tool`、`busy_elapsed_s`、`queue_depth` 与缓存 COM 快照。
  - **`analyze_model(edges)` 1-RPC 快速路径 + 服务端不变态缓存（`SolidWorksService.Analyze.cs`）**：新增 `TryExtractCurveParamsFast` 优先经单次 `IEdge.GetCurveParams2()` 跨进程 RPC 解包曲线类型与端参（直线边 COM 往返由 6 次降至 1 次，圆弧由 7 次降至 2 次，保留 `GetCurveParams3()` 自动回退）；同时按 `(document, stateVersion, updateStamp, precision)` 缓存完整 `ReadEdges` 结果，同态重复读取毫秒级返回。
  - **多文档累积防膨胀告警（`adapters/claude/server.py`）**：`submit_feature_graph` / `rebuild_from_ir` 在新建文档完成后若检测到当前打开文档数 `> 10`，显式回显 `open_docs=N | WARNING=OPEN_DOCUMENTS_HIGH`，避免未保存临时文档累积拖慢 SolidWorks。
  - **官方真机冒烟套件扩充至 12 项（`scripts/live_smoke_suite.py`）**：新增 `T10`（IR 面外环圆角）、`T11`（零额外 COM 边长回读）、`T12`（`feature_map` 分页）。
- `v0.8.0` Phase 8 自动逆向 IR 生成器跃升（纯 Python 发布，零 C# 改动，沿用 `v0.7.0` 验证执行层 EXE，77 工具）：
  - **`save_analysis` 确定性自动 IR 扩展至常规多特征实体件与钣金基体（`adapters/claude/thin_ir_mapper.py`）**：解除“仅限薄壁/单向旋转件”的历史限制，新增普通拉伸 boss/cut（含拔模/双深/不合并）、全向旋转（`mid_plane`/`two_direction`/`reversed`）、`mirror`（`MirrorPattern` 自动关联前序节点 ID）、`sheet_metal`（`SMBaseFlange`）、`chamfer`（带边锚点）与 `shell` 自动映射。
  - **中英文基准面 + 斜面草图 + 强制携带 `sketch.frame`**：支持 `Front/Top/Right Plane` 与 `前视/上视/右视基准面`；对非轴对齐斜面草图自动映射 `ref: {face: {near: origin}}`；所有生成草图节点强制携带实测 `frame`，消除偏移/面草图重建期 `omitted 'frame'` 告警。
  - **严格失败关闭 + 保留前置节点骨架**：遇未支持特征仍严格输出 `graph=null` / `VOCABULARY_GAP`，同时在 `verification.detail.partial_nodes` 保留已映射的前置节点供 AI 复用。
- `v0.8.1` SW2026 五份实测反馈专项修复（77 工具）：
  - **根治 SW2026 官方门禁 T5 圆角失败诊断字段丢失（`SolidWorksService.Features.cs`）**：在调用 `FeatureFillet3` / `CreateDefinition(swFmFillet)` 回退前预先快照 `selected_edges` 的 `DescribeEdgeCompact`（`kind`/`length`/`mid`/`min_adj_face_width_est`），杜绝 SW2026 失败回退令旧 `IEdge` COM 代理失效导致回执退化为 `[{"i":N}]`。
  - **补齐 C# `TryReadShell` + 修复 `has_auto_features` 漏掉 `chamfer`（`SolidWorksService.Analyze.cs` / `thin_ir_mapper.py`）**：`analyze_model(features)` 现通过 `IShellFeatureData` 提取 `shell:{thickness, outward, remove_faces}`；`thin_ir_mapper._MAPPABLE_BLOCKS` 补齐 `"chamfer"`，使仅倒角件与抽壳件真正打通自动 IR。
  - **修复 STA 忙时 `/health` 无快照虚报 `comAttached=true` + 体检 D4 展示忙态（`ToolController.cs` / `cad_doctor.py`）**：无缓存快照时回显 `comAttached=false` + `comStatus="unknown_sta_busy_no_snapshot"`；`cad_doctor.py` D4 在 `busy=true` 时于摘要中显式展示 `busy=true tool=... elapsed=...s queue=...` 并标 `WARN`。
  - **`save_analysis` 自适应特征分页（`16 → 8 → 4`）+ MCP 工具描述同步（`server.py`）**：默认 `page_limit=16`（大件不再因固定 8 而变慢 3.6×），遇超时自动折半重试；同步补齐 `add_edge_feature` `edge_conditions_json`（`face_index`/`loop`/`arc`/`radius`/`center`）与 `analyze_model` `offset`/`limit`（含 `feature_map`）参数说明。
- `v0.8.2` 808 面超大件实战倒逼的 5 项架构级提速与逆向补盲（77 工具，SW2024 SP4 `H-845 Bottom Platform` 808 面实件 72+3 特征实战验证）：
  - **IR `prefer_plane: true` 跳过大件偏移面查询（`compiler.py` / `ir_schema.py`）**：支持图顶层 `prefer_plane: true` 或单草图 `sketch.ref.prefer_plane: true` / `use_face: false`，配合 `sketch.frame` 直接在偏移基准面建草图，彻底跳过 75–150s 的 `ReadFaces` 与 85s 的 `on_face` 草图开销（808 面 `Bottom Platform` 72 节点重建由 >100 分钟降至 **25 分钟**，提速 4–6×）。
  - **修复冷启动直连 RCW 跨请求丢失（`SolidWorksService.cs`）**：将 `_solidWorks` 升级为 `static` 单 STA 共享字段，解决 `ensure_ready` 冷启动拿到的 `CreateInstance` RCW 在下一次 HTTP 请求被丢弃导致 `COM_ATTACH_FAILED` 的缺陷，同时消除每次请求重复 `GetActiveObject` 开销。
  - **补齐 C# `TryReadFillet`（支持边选 + 面选 `GetFaces(0)` + `Loops`）与 `TryReadChamfer` `edges[]` 输出（`SolidWorksService.Analyze.cs` / `thin_ir_mapper.py`）**：`analyze_model(features)` 直接输出常半径圆角与倒角的真实预特征边锚点（无需耗时 30 分钟的 `feature_map` 回滚），并接入 `thin_ir_mapper` 自动 IR。
  - **`ReadFaces` 服务端不变态缓存（`SolidWorksService.Analyze.cs`）**：按 `document|stateVersion|updateStamp|precision` 缓存全量面表，与 `ReadEdges` 对齐。
  - **中文 Windows `WinError 10054` 自动重连续跑（`adapters/claude/server.py`）**：断连自动恢复关键字补齐 `10054`/`10053`/`10060`/`远程主机`/`强迫关闭`/`RemoteProtocolError`/`reset by peer`/`broken pipe`。
- `v0.8.3` 针对 SW2026 四份实测反馈的 5 项高 ROI 根因修复（77 工具）：
  - **负偏移翻转法向面拉伸方向自动补偿（`compiler/solidworks/pycompiler/compiler.py`）**：修复 `motor.SLDPRT` `Sketch3` 落在 `-Z` 翻转法向面时，`ReadExtrude` 按规范 `+datum` 归一化的 `reversed` 与面法向冲突导致凸台反向插进本体的根因；编译器自动检测 `measured_frame` 法向与规范基准面反平行（`dot < -0.9`）并翻转对应 `extrude_feature` 的 `reverse`，使面偏好重建与 `prefer_plane: true` 重建结果完全一致。
  - **`validate_part_reconstruction` 过滤 `RefAxis`/`RefPoint`/`CoordSys` 辅助特征（`cad-planner/validation/engine.py`）**：消除 `circular_pattern` 自动插入 `RefAxis` 导致的 `features.modeling_types_order` 假失败（`tyre.SLDPRT`）。
  - **`compare_parts` 新增可选 `verification_policy="geometry_equivalent"`（`adapters/claude/server.py` / `tool-schemas.json`）**：默认 `"strict"` 100% 向后兼容；显式传入 `verification_policy="geometry_equivalent"` 且 `detail="faces"` 触发 `geometry_equivalent=true(face_segmentation_only)` 时，返回 `verified_criteria=PASS_GEOMETRY_EQUIVALENT`。
  - **`ReadExtrude` `up_to_surface` 目标面锚点提取 + 自动 IR 映射（`SolidWorksService.Analyze.cs` / `thin_ir_mapper.py`）**：读取 `IExtrudeFeatureData2.GetEndConditionReference` 输出 `up_to_face`（`near`/`kind`/`radius`/`normal`），自动 IR 直接映射为 `up_to: {face: ...}` 而不再报 `RESOLVER_GAP`。
  - **非相邻 `parent_sketch` 关联（`SolidWorksService.Analyze.cs` / `thin_ir_mapper.py`）**：特征树读取为拉伸/旋转/基体法兰输出 `parent_sketch`，`thin_ir_mapper` 按 `parent_sketch` 精准关联非相邻草图（解决 `RefPlane`/`Fillet` 夹在草图与切除特征之间时的映射失败）。
- `v0.8.4` 装配体配合与嵌套子装配寻址专项升级（SW2026 `scissor`/`box`/`ROVER` 实测反馈 A1–A5 全覆盖，77 工具）：
  - **组件默认基准面配合（A1，`SolidWorksService.Assembly.cs` / `ir_schema.py` / `resolver.py`）**：`add_mate` 与 IR `mate` 锚点新增 `kind="datum_plane"`（`datum: "front"|"top"|"right"` 映射为组件内前 3 个 `RefPlane`，全语言无关，零额外 COM 查询）。
  - **装配体自有基准面配合（A2，`SolidWorksService.Assembly.cs` / `ir_schema.py` / `compiler.py`）**：支持 `component: "@assembly"` + `kind: "datum_plane"`，直接选中顶层装配体自身的 Front/Top/Right 基准面参与配合。
  - **嵌套子装配子组件寻址（A3，`SolidWorksService.Assembly.cs` / `ir_schema.py` / `compiler.py`）**：`FindComponentByName` 支持 `"子装配-1/子零件-1"` 路径查找（`GetComponents(false)` + `GetChildren()` 逐层回退）；IR `mate.sides[].component` 支持 `"<node_id>/<child_name>"`，编译期自动替换 `<node_id>` 为运行期子装配实例名。
  - **`swept_surface` 与 `line-line` 角度配合支持（A4，`ir_schema.py` / `feature-graph.schema.json` / `resolver.py`）**：`anchor_kinds_face` 新增 `swept_surface`（按 `near` 最近面代表点解析），`line` 边锚点新增 `dir` 方向消歧。
  - **`circle` 边锚点圆心匹配兜底与文档/报错增强（A5，`resolver.py` / `recipe-usage.md` / `SolidWorksService.Assembly.cs`）**：`resolve_component_entity_by_anchor` 对 `kind="circle"` 新增 `edge.center`（+ 可选 `radius`/`dir`）匹配兜底，直接兼容 `analyze_assembly(mates)` 圆心坐标，不再强迫查 `edge.mid`；同步更新 `mapping_assembly` 规则与 `ADD_MATE_FAILED` 诊断提示。
- `v0.8.5` 回归紧急热修 + 自动 IR 突破 + 契约文档同步（77 工具）：
  - **修复 `v0.8.3` 翻转法向面方向补偿对历史 IR 的二次取反回归（P0-1，`compiler.py` / `thin_ir_mapper.py`）**：`FLIPPED_FACE_NORMAL` 自动翻转改为**仅对带 `auto_generated: true`（由 `thin_ir_mapper` 自动生成）或 `compensate_flipped_face_normal: true` 的图生效**；既有手工/历史 IR（如 `Wheel.main_ir_v0512`）100% 保持显式 `reversed` 原语义（同时输出信息告警），彻底消除向后不兼容破坏。
  - **自动 IR 补齐 `Mirror` 面基准、`CirPattern` 与共享/吸收草图（P0-2，`SolidWorksService.Analyze.cs` / `thin_ir_mapper.py`）**：`TryReadMirror` 在 `plane_is_face=true` 时输出 `plane_face` 锚点并映射为 `mirror.plane.face`；`TryReadPattern` 为过原点主轴的 `CirPattern` 输出结构化 `circular_pattern` 并接入自动 IR；`ReadExtrude` 同步为 `offset_from_surface` 提取 `up_to_face` 与 `offset_distance`；`parent_sketch` 兼容 `GetFirstSubFeature()` 且 `thin_ir_mapper` 保留 `seen_sketches` 支持共享草图复用。
  - **`compare_parts` 可选 `geometry_equiv_tol_pct`（默认 `0.5%`，P0-3，`server.py` / `tool-schemas.json`）**：默认严格阈值 `0.5%` 不变，允许调用方显式调整细分面积容差（如 `geometry_equiv_tol_pct=1.5`），并在输出与 docstring 中明确写明触发条件。
  - **`add_mate` MCP 描述、契约与内部注释全同步（`server.py` / `tool-schemas.json` / `SolidWorksService.Assembly.cs` / `test_schema_contract.py`）**：补齐 `datum_plane`（`0=front, 1=top, 2=right`）、`@assembly`、嵌套路径 `'subasm-1/child-1'` 与 `b_index` 说明，并在 `test_schema_contract.py` 新增 `find_doc_drift()` 防呆断言。
- `v0.8.6` `mid_plane` 深度修复 + `partial_nodes` 保留 + 装配体 A4r/A6 解析增强（77 工具）：
  - **`ReadExtrude` 为 `mid_plane` 输出 `depth` + 自动 IR 精确回填（`SolidWorksService.Analyze.cs` / `thin_ir_mapper.py`）**：修复 `H-845_Actuator_Bracket` 5 个 `mid_plane` 拉伸缺少 `depth` 导致自动 IR 校验失败的根因；对旧分析文件在 `thin_ir_mapper` 中按 `D1@<FeatureName>` 精确前缀回填，绝不误取草图 `D1@Sketch16`。
  - **IR 校验失败保留 `partial_nodes`（`thin_ir_mapper.py`）**：`build_auto_ir` 在 `validate(graph)` 失败时透传 `partial_nodes=graph.nodes`，不再清空已映射的前序节点。
  - **`TryReadFillet` 补齐扩展圆角元数据（`SolidWorksService.Analyze.cs`）**：补充输出 `asymmetric`/`distance2`、`overflow_type`、`conic_type`、`keep_features`、`constant_width`、`fillet_type`，便于定位 `cone`/`bspline`/`cylinder` 混合面差异。
  - **装配体 A6 密集螺纹圆心消歧 + A4r `line`/`swept_surface` 解析增强（`resolver.py` / `recipe-usage.md`）**：`circle` 圆心回退在唯一最近圆心 `<1µm` 且与次近圆心间距 `>5µm` 时自动消歧（修复 25µm 螺母螺纹双圆误报歧义），歧义报错增加改传 `edge.mid` 提示；`line` 边锚点新增点到直线距离 + 平行方向回退（直接兼容 `EntityParams` 直线任意点）；`swept_surface` 搜索半径放宽至 `50mm` 并优先非平面/非柱面；`mapping_assembly` 补充 A2r/A7 已知缺口说明。
- `v0.8.7` 圆角 `KeepFeatures` 与倒角 `TangentPropagation` 默认值对齐 SolidWorks UI（77 工具，SW2024 SP4 `H-845_Actuator_Bracket` 实机验证）：
  - **修复 `FeatureFillet3` 漏设 `swFeatureFilletKeepFeatures` 与 `InsertFeatureChamfer` 漏设 `swFeatureChamferTangentPropagation`（`SolidWorksService.Features.cs`）**：此前圆角默认 `KeepFeatures=false`、倒角默认 `TangentPropagation=false`，导致 `H-845_Actuator_Bracket` 等相交圆角+倒角件重建时出现 `dV=-1.5573%` 与 8 个多余锥面；现对齐 SolidWorks UI 默认值（圆角 `keep_features=true`，倒角 `propagate_tangent=true`），并支持通过 `keep_features` / `propagate_tangent` 显式覆盖。
  - **全链路透传 `propagate_tangent` 与 `keep_features`（`SolidWorksService.Analyze.cs` / `thin_ir_mapper.py` / `lowering.py` / `ir_schema.py` / `server.py` / `tool-schemas.json`）**：`TryReadChamfer` 同步输出 `propagate_tangent` 与 `keep_features`，`thin_ir_mapper` 自动 IR 与 `lowering` 完整透传。
- `v0.8.8` `feature_map` 性能深度优化与跨版本 12 项实机冒烟测试基线（77 工具，SW2024 SP4 实机验证）：
  - **`feature_map` 提速 2.14×（`168.9 s → 78.8 s`，消除 120s 超时，`SolidWorksService.Analyze.cs`）**：回滚循环内关闭 `EnableGraphicsUpdate` 与 `EnableFeatureTree`；`created_faces` 改由 `feat.GetFaces()` 直接读取（消除每步全实体扫描 100+ 面）；仅在边消费特征（`Fillet`/`Chamfer`/`EdgeFlange`/`Hem`）前后执行边快照，其余特征仅读 3 个拓扑计数；直线边按 `|du - chord| < 1e-6` 跳过 `Evaluate2`/`IGetCurve`（1 次 COM 替代 5 次）；日志新增 `rollback`/`snap`/`diff` 分段耗时。
  - **跨版本 12 项实机冒烟测试基线文档（`docs/LIVE_SMOKE_BASELINE.md` / `docs/live-smoke-baseline-v0.8.8-sw2024.json`）**：汇总 T1–T12 在 SW2024 SP4、SW2025 SP5、SW2026 SP0 的验证状态、标准执行命令与已知跨版本差异。
- `v0.8.9` `feature_map` 软预算防卡死 + `created_faces` 契约修复 + 共享草图 `<N>` 与 `offset_from_surface` 全链路接线（77 工具）：
  - **`feature_map` 90s 软时间预算防队头阻塞（`SolidWorksService.Analyze.cs`）**：在每个回滚停靠点与 `SnapshotTopology` 边循环内检查 `budgetMs=90000`（低于 120s 客户端超时），触达后立即停止、恢复回滚条与 UI 刷新并返回已收集部分结果 + `budget_exceeded=true` / `next_offset` / `stopped_at_feature` / `elapsed_ms`，彻底消除大件后页（如 `Excavator offset=25`、`wheel03`）120s 空超时并卡死执行层队列的问题。
  - **修复 `feature_map` `created_faces` 缺失 `area` 与静默截断（`SolidWorksService.Analyze.cs` / `live_smoke_suite.py`）**：补回 `area = R6(ff.GetArea())`；单特征面数上限由 32 提至 64，超出时显式输出 `created_face_count` 与 `created_faces_truncated=true`；`T12` 冒烟新增 `point`/`planar`/`area` 字段校验。
  - **自动 IR 两遍预扫描共享草图 `<N>`（`thin_ir_mapper.py`）**：先预扫描全部 `ProfileFeature`（含去除 `<N>` 后缀的基名索引），解决 `wheel03`/`Wheel` 中 `Sketch3<3>`/`Sketch2<2>` 排在 `Cut-Extrude2` 之后导致的单遍查找失败。
  - **`offset_from_surface` 全链路接线（`SolidWorksService.Features.cs` / `thin_ir_mapper.py` / `ir_schema.py` / `feature-graph.schema.json` / `compiler.py` / `lowering.py` / `server.py` / `tool-schemas.json`）**：打通 `up_to_face` + `offset_distance` 从提取、自动 IR、校验、编译到 `swEndCondOffsetFromSurface` 执行（解开 `Excavator Cut-Extrude11` 首个 gap）。
  - **文档与口径同步**：更新 `docs/LIVE_SMOKE_BASELINE.md` SW2026 SP0 为 `12/12 PASS`（`v0.8.8` 实测确认）；明确注明 `PASS_GEOMETRY_EQUIVALENT` 为面积等价分类，**不等同于拓扑 EXACT / 严格 `verified`**；提示长会话建议先 `close_document(close_all=True)` 或重启 SolidWorks 后再做几何测量。
- `v0.9.0` 大型装配体里程碑 — `width` 四面配合 + 按零件路径共享缓存 + `face_index`/`edge_index` 直选逃生口（77 工具，SW2024 SP4 实机验证）：
  - **新增 `width`（宽度）配合全链路支持（`SolidWorksService.Assembly.cs` / `ir_schema.py` / `feature-graph.schema.json` / `lowering.py` / `server.py` / `tool-schemas.json`）**：`MATE_TYPES` 新增 `"width"`（28 词汇集 / 156 tokens）；IR `sides` 支持 4 实体（前 2 个为 width 对 Mark=1，后 2 个为 tab 对 Mark=16，Centered `WidthMateOption=0`）；`add_mate` 新增可选 `c_*`/`d_*` 参数。直接解锁斯图尔特平台主装配体 `H-845 Assembly Aug 14.SLDASM` 全部 **48 个 `width` 配合**。
  - **`analyze_assembly(faces|edges)` 按 `(partPath, config, kind)` 共享缓存 + 90s 软预算（`SolidWorksService.Assembly.cs` / `compiler.py` / `resolver.py`）**：同一 `.SLDPRT` 的多个实例（如 24 个 Pin Assembly、6 个 Actuator Bracket）在服务端与编译器两级共享组件局部面/边缓存；同时在枚举循环内增加 **90s 软时间预算**（触达后返回 `budget_exceeded=true`），彻底消除 808 面组件单次阻塞 >750s 锁死执行层队列的问题。
  - **IR mate 锚点新增 `face_index` / `edge_index` 直选逃生口（`ir_schema.py` / `resolver.py`）**：支持直接传入 `{"kind": "plane", "face_index": N}` 或 `{"kind": "circle", "edge_index": N}`（零 `analyze_assembly` COM 查询，与零件级 `resolve_face_by_anchor` 对齐）。
  - **强化 `T12` 实机冒烟断言（`scripts/live_smoke_suite.py`）**：扩展覆盖实体特征段并强制校验 `created_faces_checked >= 1`（`point`/`planar`/`area`）。
- `v0.9.1` 软预算安全兜底 + 装配焦点恢复 + 圆锥圆角 + `LPattern` 自动 IR（77 工具）：
  - **装配 `budget_exceeded` 严格 fail-closed + 60s 软预算收紧（`resolver.py` / `SolidWorksService.Assembly.cs` / `SolidWorksService.Analyze.cs`）**：`_analyze_assembly_payload` 遇到 `budget_exceeded=true` 时**拒绝写入缓存**，直接抛出 `FeatureError(code="ASSEMBLY_READ_BUDGET_EXCEEDED")` 并携带 `elapsed_ms` 与 `face_count`/`edge_count`，提示改用 `face_index`/`edge_index` 逃生口；`ReadComponentEntities` 与 `BuildFeatureMap` 软预算统一由 `90s` 收紧至 `60s`（且组件枚举每 4 个实体检查一次时钟），避免逼近 120s HTTP 超时。
  - **组件实体缓存失效保护（`SolidWorksService.Assembly.cs` / `SolidWorksService.cs`）**：`_compEntityCache` 缓存键加入 `compDoc.GetUpdateStamp()`（`path|config|stamp|kind`），并在 `close_document`（单文档/全量关闭）时调用 `ClearComponentEntityCache()` 防止跨会话/修改后命中陈旧拓扑。
  - **`add_mate` 活动装配焦点恢复 + 可选 `rebuild` + `width` 四侧变换（`SolidWorksService.Assembly.cs` / `server.py` / `ir_schema.py` / `lowering.py` / `tool-schemas.json`）**：捕获初始 `asmTitle`，若 SolidWorks 在 `AddMate5`/`EditRebuild3` 后将焦点切至零件文档（导致后续配合报 `WRONG_DOCUMENT_TYPE`），自动无重建 `ActivateDoc3` 切回装配体；新增可选 `rebuild: bool = True` 支持批量配合延迟重建；`width` 配合额外回传 `c_transform` / `d_transform`（跳过 `@assembly`）。
  - **圆角 `conic` 圆锥截面全链路支持（`SolidWorksService.Features.cs` / `SolidWorksService.Analyze.cs` / `thin_ir_mapper.py` / `ir_schema.py` / `lowering.py` / `server.py` / `tool-schemas.json`）**：`FeatureFillet3` 直传 `conic_rho`（第 4 参）与 `conic_type`（第 7 参，0=Circular / 1=ConicRho / 2=ConicRadius / 3=CurvatureContinuous），`CreateDefinition` 回退同步设置 `ConicTypeForCrossSectionProfile`；`TryReadFillet` 回读 `conic_rho`（优先 `D3` 尺寸 `SystemValue`，回退 `DefaultConicRhoOrRadius`）；`thin_ir_mapper._fillet_node` 自动透传并支持从 `dimensions` `D3` 回退。
  - **`LPattern` 线性阵列自动 IR 映射（`SolidWorksService.Analyze.cs` / `thin_ir_mapper.py`）**：`TryReadPattern` 对 `ILinearPatternFeatureData` 输出结构化 `linear_pattern`（`count`/`spacing`/`direction`/`flip`/`geometry_pattern`/`features`），新增 `_linear_pattern_node`（单种子特征）解锁 `Excavator LPattern1`。
  - **契约文档与 `find_doc_drift()` 同步（`tool-schemas.json` / `server.py` / `test_schema_contract.py`）**：同步 `add_mate.description` 与 `output`（`width`、`c_component`/`d_component`、`mark 16`、`c_transform`/`d_transform`、`rebuild`），并将关键 token 纳入 `find_doc_drift()` 门禁；统一编译器离线测试口径（`pytest compiler/solidworks/pycompiler/tests`：`test_compiler.py` 68 + `test_ir_schema_contract.py` 1 = `69 passed`）。
- `v0.9.2` 自动 IR 逆向三大根因修复 — 多区域 `region_indices` + 拉伸 `From` 起始条件 + 圆角混合选集全量合并（77 工具，SW2024 SP4 实机验证）：
  - **多区域草图 `region_indices` 自动回读与映射（`SolidWorksService.Analyze.cs` / `thin_ir_mapper.py`）**：`ReadExtrude` 读取 `ed2.Contours` 并通过排序后的环边几何签名（规避 `AccessSelections` 回滚后 COM 包装 `IUnknown` 指针不一致问题）映射为父草图 0 基 `region_indices`，同时输出 `sketch_region_count` / `contour_count`；`thin_ir_mapper._extrude_node` 透传 `region_indices`（解锁 `05Shoes Cut-Extrude4` 等多区域草图）。
  - **拉伸 `From` 起始条件全量提取与平面平移（`SolidWorksService.Analyze.cs` / `thin_ir_mapper.py`）**：`ReadExtrude` 读取 `ed2.FromType`（`0=sketch_plane`、`1=surface`、`2=vertex`、`3=offset`）、`FromOffsetDistance`、`FromOffsetReverse` 与 `GetFromEntity()`（平面/基准面/顶点）；`thin_ir_mapper._apply_extrude_from_condition` 自动沿草图法向平移 `sketch_node` 的 `frame.origin` 与 `ref.offset`（SW2024 实测确认 `FromOffsetReverse=false` 沿 `+sketch_normal`），非平行曲面诚实报 `RESOLVER_GAP`（根治 `Wheel Cut-Extrude2` 与 `wheel03 Cut-Extrude2` 共享草图平面错位）。
  - **`TryReadFillet` 四源合并去重（`SolidWorksService.Analyze.cs`）**：将 `Edges` / `GetFaces(0)` / `Loops` / `Features` 从互斥的 `if / else if / else` 改为**全量并集**（同时支持特征选边），按 COM `IUnknown` 指针 + `(kind, mid, length)` 双重去重，边数上限由 128 提至 512，并输出 `source_counts` 便于诊断（根治混合选集漏边，如 `Wheel Fillet1` 4→42）。
- `v0.9.3` 大型装配体配合批处理与分阶段耗时诊断（**78 工具**）：
  - **新增 `add_mates` 批量配合工具（`SolidWorksService.Assembly.cs` / `ToolController.cs` / `server.py` / `tool-schemas.json`）**：与 `insert_components` 对齐，单次调用批量执行多条 `AddMate5`；批内缓存组件句柄（`GetComponents(true)`）与各组件面/边数组（避免 181 条配合重复封送 `GetBodies3`/`GetFaces`/`GetEdges`）；默认冻结 `EnableFeatureTree` 与 `EnableGraphicsUpdate`（`try/finally` 保证恢复）；每条配合后防焦点漂移 `RestoreActiveDoc`；批次末尾统一执行**一次** `EditRebuild3()`。
  - **`add_mate` 分阶段耗时打点与延迟重建提速（`SolidWorksService.Assembly.cs`）**：记录 `resolve` / `select` / `solve` / `rebuild` / `readback` / `total`（ms）写入 `execution.log` 与 `timing_ms={...}`；单次调用内复用 `compCache` 消除重复 `FindComponentByName`；当 `rebuild=false` 时跳过 `LastMateName` 全树扫描与 `TransformJson` 回读；`RestoreActiveDoc` 移入 `finally` 确保持久恢复装配体焦点（即使配合失败）。
  - **`submit_feature_graph` / 编译器新增 `defer_mate_rebuild`（`compiler.py` / `server.py` / `tool-schemas.json`）**：开启后自动对除最后一条外的所有 `mate` 节点下发 `rebuild=false`，无需改写现有 IR 文件即可消除 180 次冗余整装重建。
- `v0.9.4` **重大性能突破 — 全局 `ISldWorks.CommandInProgress` 作用域 + `GetComponentByName` O(1) 查找（78 工具，SW2024 SP4 实机验证 ~400×–8000× 提速）**：
  - **根治跨进程 COM 性能瓶颈（`SolidWorksService.cs` / `ToolController.cs`）**：在 STA 单线程入口围绕每次工具调用启用 `ISldWorks.CommandInProgress = true`（`try/finally` 保证恢复），避免 SolidWorks 在每两条跨进程 COM 调用之间刷新空闲 UI/OLE 消息泵。
  - **组件查找 O(1) 优先 + `datum_plane` 复用批内缓存（`SolidWorksService.Assembly.cs`）**：`FindComponentByName` 优先调用 `asm.GetComponentByName(name)`（1ms），未命中再回退 `GetComponents(true/false)`；`GetComponentEntityCached` 的 `datum_plane` 分支同步复用 `compCache`。
  - **SW2024 SP4 `H-845`（74 组件）实机对比**：
    - 808 面 `H-845 Bottom Platform-1` `analyze_assembly(faces)`：`>750s` 假死 / `117s` 截断 → **`5.25s` 全量 `808/808`（零截断）**
    - `m1..m29`（28 条索引配合，`add_mates`）：`1334.9s`（22m15s）→ **`3.34s`（28/28 PASS，末批 `rebuild_ms=18ms`）**；最慢单条 `m28` `338.94s → 74ms`（4580×）、`m29` `332.19s → 41ms`（8102×）。
- `v0.9.5` 实机验收收敛 — 同名组件顶层优先 + `from_type=offset` 回归修复 + 用户基准面镜像 + `width` 对齐归一化 + 载荷契约门禁（78 工具）：
  - **顶层同名组件优先（`SolidWorksService.Assembly.cs` `FindComponentByName`）**：当传入不含 `/` 的裸名称（如 `motor-1`）时，严格拒绝 `asm.GetComponentByName` 返回的嵌套子件（如 `tyre motor assembly-1/motor-1`），仅匹配顶层组件；根治 `ROVER_no_toolbox` 顶层与子装配同名组件配合静默错配（171mm 偏移）。
  - **修复 `from_type=offset` 草图平移回归（`thin_ir_mapper.py`）**：保留已验证通过的 `from_type=surface` 与 `vertex` 平移；不再对 `from_type=offset`（如 `Wheel n11` / `wheel03 n16` 辐条拉伸）平移 `sketch.ref/frame`。
  - **用户创建基准面镜像支持（`SolidWorksService.Analyze.cs` / `thin_ir_mapper.py` / `ir_schema.py` / `lowering.py`）**：`TryReadMirror` 读取 `IRefPlane.Transform` 输出 `plane_ref` / `plane_offset`（及 `plane_point` / `plane_normal`）；IR `mirror.plane` 支持可选 `offset`，`lower_mirror` 自动插入偏移基准面并镜像（解锁 `Excavator Mirror1` 的 `Plane3`）。
  - **`width` 配合 `alignment` 归一化（`SolidWorksService.Assembly.cs`）**：`analyze_assembly(mates)` 对 Centered `width` 配合统一输出 `alignment="closest"` 与 `width_option=0`（原始值不同时记录在 `raw_alignment`），消除 48 条 `width` 中的 35 条假差异。
  - **`add_mates` 载荷契约对齐与 AST 门禁（`server.py` / `tool-schemas.json` / `test_schema_contract.py`）**：`server.py` 改传与 `tool-schemas.json` 一致的 `mates_json`（C# 仍保留 `mates` 数组直调别名）；新增 `find_payload_drift()` 静态 AST 门禁，校验 `_call("<tool>", {...})` 字面量键与契约一致。
- `v0.9.6` **`05Shoes.SLDPRT` 完全攻克（`1-52-138-86` EXACT，9 位小数全同）+ 实体镜像 + `through_all_both` 回退 + `face_index` 类型校验（78 工具，SW2024 SP4 实机验证）**：
  - **`through_all_both` 切除自动回退（`SolidWorksService.Features.cs`）**：在独立偏移基准面草图轮廓与实体边界相切（如 `05Shoes Cut-Extrude2` 的 U 形桥段）导致 `FeatureCut4(singleDir=true, swEndCondThroughAllBoth)` 返回 `null` 时，自动依次回退双侧 `swEndCondThroughAll` 与 `swEndCondMidPlane(10m)`。
  - **实体镜像 `mirror.bodies` 全链路支持（`SolidWorksService.Features.cs` / `SolidWorksService.Analyze.cs` / `ir_schema.py` / `lowering.py` / `compiler.py` / `thin_ir_mapper.py`）**：`create_pattern(mirror)` 支持 `bodies_json`（Mark=256，`InsertMirrorFeature2(MirrorBody=true, MergeSolid=true)`）；`TryReadMirror` 检测 `PatternBodyArray` 输出 `mirror_bodies=true`；IR `mirror` 节点支持 `bodies`（与 `features` 互斥）。
  - **`face_index` / `edge_index` 几何类型快速失败校验（`SolidWorksService.Assembly.cs` / `lowering.py`）**：`lower_mate` 对直选索引锚点透传 `*_expected_kind`，`add_mate` 与 `add_mates` 在调用 `AddMate5` 前校验实际面/边类型（`plane`/`cylinder`/`cone`/`sphere`/`line`/`circle`），不匹配直接返回 `ENTITY_KIND_MISMATCH`（防止 `H-845 Concentric40` 类错面 200s+ 挂起）。
- `v0.9.7` 完整圆角全链路 + 偏置实体镜像根治 + `geometry_pattern` 读回 + `lowering.py` 载荷契约门禁（78 工具，SW2024 SP4 实机验证）：
  - **偏置/不接触实体镜像根治（`SolidWorksService.Features.cs` / `SolidWorksService.Surface.cs`）**：`create_pattern(mirror)` 与 `surface_finish_feature(mirror_body)` 在 `InsertMirrorFeature2(..., Merge=true, ...)` 对不接触实体返回 `null` 时自动以 `Merge=false` 重试（保留多实体而非失败），并修正失败提示回显实际 `bodies_json`。
  - **完整圆角 `FullRound`（`fillet_type=3`, `radius=0`）全链路打通（`SolidWorksService.Analyze.cs` / `SolidWorksService.Features.cs` / `ir_schema.py` / `lowering.py` / `compiler.py` / `thin_ir_mapper.py` / `server.py` / `tool-schemas.json`）**：`TryReadFillet` 读取 `GetFaces(3/4/5)` 输出 `face_set1/2/3`；`add_edge_feature` 支持 `full_round_faces_json`（按 Mark 2/512/4 选面，调用 `swFeatureFilletType_FullRound` 并支持 `CreateDefinition` 回退）；IR `fillet` 支持 `mode: "full_round"` + `face_sets`（3 组面锚点），无 `face_set1..3` 的旧 JSON 诚实报 `RESOLVER_GAP`（不再误报 `"fillet requires positive radius"`）。
  - **`TryReadMirror` `geometry_pattern` 与安全 `mirror_bodies`（`SolidWorksService.Analyze.cs` / `ir_schema.py` / `lowering.py` / `thin_ir_mapper.py`）**：读取 `IMirrorPatternFeatureData.GeometryPattern` 并透传至 IR `mirror.geometry_pattern`（修复 `05Shoes Mirror1` 半边丢失）；读取 `IMirrorSolidFeatureData.PatternBodyArray` 输出 `body_names`，仅当存在 `body_names` 或 `body_count==1` 时自动映射，多实体缺少实名时 fail-closed 报 `RESOLVER_GAP`（不再硬编码 `[0]`）。
  - **`*_expected_kind` 契约全同步 + `lowering.py` AST 载荷防漂移门禁（`server.py` / `tool-schemas.json` / `test_schema_contract.py`）**：补齐 `add_mate` / `add_mates` 的 `a_expected_kind..d_expected_kind` 与 `create_pattern.bodies_json` 镜像说明；`find_payload_drift()` 同步扫描 `compiler/solidworks/pycompiler/lowering.py` `Op("<tool>", {...})` 载荷键，杜绝编译层与契约漂移。
- `v0.9.8` `Excavator` 核心卡点攻克 — 双向 `through_all_both` 根治 + `offset_from_surface` `offset_reverse` + 几何 `region_anchors` + `HoleWzd` 提取与映射（78 工具，SW2024 SP4 实机验证）：
  - **根治 `through_all_both` 仅切单侧（`SolidWorksService.Features.cs`）**：修复 `FeatureCut4(Sd=true, T1=swEndCondThroughAllBoth, T2=0)` 在 SolidWorks 中仅切除方向 1 的 API 陷阱，统一改为 `Sd=false, T1=ThroughAll, T2=ThroughAll`，并将 `through_all_both` 回退提前到 `ISketchRegion("all")` 之前；`Excavator` 前 6 节点（`n1..n6`）在 SW2024 SP4 实测由 `22/56/36` 恢复为与 SW2026 原件 **9 位小数完全一致**的 `21/55/36`（`plane=16.632773028`, `cylinder=1.476491644`），`n1..n26` 体积误差由 `+33.88%` 骤降至 `-1.53%`。
  - **`offset_from_surface` `offset_reverse` / `translate_surface` 全链路 + 自动反转重试（`SolidWorksService.Analyze.cs` / `SolidWorksService.Features.cs` / `ir_schema.py` / `lowering.py` / `thin_ir_mapper.py` / `server.py` / `tool-schemas.json`）**：`ReadExtrude` 读取 `ed2.GetReverseOffset(true)` 与 `GetTranslateSurface(true)`；`FeatureExtrusion3` / `FeatureCut4` 透传 `OffsetReverse1` / `TranslateSurface1` 并在 `offset_from_surface` 首次返回 `null` 时自动尝试反转 `OffsetReverse1`；`Excavator_v096_partial37` 在 SW2024 SP4 突破原 `n27`（`Boss-Extrude9`）卡点，**37/37 节点全量建成**（`67.68s`，`bbox_dz=1.186 m` 对齐原件）。
  - **多区域草图几何锚点 `region_anchors`（`SolidWorksService.Analyze.cs` / `SolidWorksService.Features.cs` / `ir_schema.py` / `lowering.py` / `thin_ir_mapper.py`）**：`ReadExtrude` 输出 3D 环质心 + 边数 + 周长锚点 `region_anchors`；`SelectSketchRegions` 兼容整数下标与几何锚点对象（不受草图翻轴与重建区域数变化影响）；`thin_ir_mapper` 优先映射 `region_anchors`。
  - **`TryReadHoleWizard` + `HoleWzd` 自动 IR 映射（`SolidWorksService.Analyze.cs` / `thin_ir_mapper.py`）**：提取 `IWizardHoleFeatureData2`（类型/孔径/深度/端条件/沉头参数及子草图 2D/3D 定位点）；`thin_ir_mapper` 自动跳过 `HoleWzd` 吸收的子定位草图（含 `3DProfileFeature`），将 2D 简单/定位销孔映射为 IR `hole` 节点，3D/复合孔诚实报 `RESOLVER_GAP`。
- `v0.9.9` `Excavator` 68 节点全自动对齐与大件圆角加速 — 原生 `from_offset` + `contour_count` 3D 补全 + `swWzdHoleTypes_e` 归一化 + `knit_surfaces`/单实体跨语言回退 + IR `edge_indices` 直选（78 工具，SW2024 SP4 实机验证）：
  - **原生 `from_offset` / `from_offset_reverse` 全链路（`SolidWorksService.Features.cs` / `ir_schema.py` / `lowering.py` / `thin_ir_mapper.py` / `server.py` / `tool-schemas.json`）**：`FeatureExtrusion3` / `FeatureCut4` / 薄壁拉伸原生透传 `swStartConditions_e.swStartOffset` + `StartOffset` + `FlipStartOffset`；`thin_ir_mapper` 对 `from_type="offset"` 直接下发 `from_offset`（不再平移共享草图），同时修复 `Excavator` `Cut-Extrude11` / `Boss-Extrude10` / `Boss-Extrude11` 且 100% 兼容 `Wheel` / `wheel03` 共享草图。
  - **修复多区域 `contour_count` 静默丢轮廓（`SolidWorksService.Analyze.cs` / `thin_ir_mapper.py`）**：`ReadExtrude` 在精确边签名未命中时增加 3D 质心邻近匹配（`<5 mm`）补全全部轮廓；`thin_ir_mapper` 在 `matched_count < contour_count` 时 fail-closed 报 `RESOLVER_GAP`（杜绝 `Boss-Extrude9` 丢第 4 轮廓）。
  - **`TryReadHoleWizard` 全量 `swWzdHoleTypes_e`（0..90）归一化（`SolidWorksService.Analyze.cs`）**：修复 `IWizardHoleFeatureData2.Type=25`（`swHoleThru`）误输出 `type_25` 的缺陷，统一归一化为 `hole`/`counterbore`/`countersink`/`tap`/`pipe_tap`/`*_slot`。
  - **实体镜像 `knit_surfaces` + 单实体跨语言回退（`SolidWorksService.Analyze.cs` / `SolidWorksService.Features.cs` / `ir_schema.py` / `lowering.py` / `thin_ir_mapper.py` / `server.py` / `tool-schemas.json`）**：`TryReadMirror` 读回 `KnitSurface` 与 `Merge`；`create_pattern(mirror)` 支持 `knit_surfaces` 且对单实体零件在源名未命中（如 EN `Cut-Extrude22` vs ZH `切除-拉伸12`）时自动回退单实体；`thin_ir_mapper` 对 `body_count==1` 优先输出语言无关的 `bodies: [0]`。
  - **IR `fillet` / `chamfer` 新增 `edge_indices` 直选逃生口（`ir_schema.py` / `compiler.py`）**：支持直接传入 `edge_indices: [i, ...]` 跳过每节点 `analyze_model(edges)` 全量读取，显著降低 `Bottom Platform` / `Bottom Arm` 等多圆角/倒角大件重建耗时。
- `v0.9.10` 3D 定位 `HoleWzd` 全栈打通 + `direct_edge_coords` 免全量读边加速 + `add_edge_feature` 分阶段计时（78 工具，SW2024 SP4 实机验证）：
  - **3D 定位 `HoleWzd`（`3DProfileFeature`）全链路原生支持（`SolidWorksService.Analyze.cs` / `SolidWorksService.Features.cs` / `ir_schema.py` / `lowering.py` / `compiler.py` / `thin_ir_mapper.py`）**：`TryReadHoleWizard` 从孔圆柱面 `feat.GetFaces()` 精确提取 `axis` 与 `axis_origin`；IR `hole` 正式支持三模式（传统 `ref.node_face`、2D `on+center`、3D `point+axis`）；`thin_ir_mapper` 自动映射带 `axis` 的 3D 定位孔（正式打通 `Excavator` `Ø25.0mm Dowel Hole1/2` 自动 IR 最后一块拼图！）；`CreateHoleWizard` `through=true` 回退升级为真双向 `ThroughAll`。
  - **`direct_edge_coords` 免读边加速 + `add_edge_feature` 分阶段计时（`compiler.py` / `lowering.py` / `SolidWorksService.Features.cs`）**：图或节点开启 `direct_edge_coords: true` 时，纯坐标 `edges: [{near:[x,y,z]}]` 直接以 `edges_json` 下发 C# STA 3D 几何匹配，跳过每节点 `analyze_model(edges)` HTTP/JSON 往返；`add_edge_feature` 新增 `timing_ms={resolve, create, total}` 回执与日志打点。
- `v0.9.11` 六份实机验收反馈大收敛 — 模型可见契约/子技能全同步 + 跨语言默认配置别名 + 轻量化装配质量解析 + `curve_pattern` 实体阵列 + `ExtruThin` 基体修复 + `partial_graph`（78 工具）：
  - **模型可见 IR 契约、子技能与 `tools/list` 描述全同步 + 防漂移门禁（`feature-graph.schema.json` / `fillet-chamfer-cnc` / `server.py` / `test_schema_contract.py`）**：补齐 `fillet.mode/face_sets/edge_indices/direct_edge_coords`、`chamfer.edge_indices`、`extrude.region_anchors/from_offset/from_offset_reverse/offset_reverse/translate_surface`、`mirror.bodies/geometry_pattern/knit_surfaces`、`hole` 三模式与 `curve_pattern`（含 `bodies`）；移除 `fillet-chamfer-cnc` 过时的“不支持 full-round”限制；修正 `README.md` 与 C# 注释中的 FullRound Mark 为 `2/512/4`；扩展 `find_doc_drift()` 对 `server.py` 描述与 `feature-graph.schema.json` 双向断言。
  - **多语言默认配置别名 + 轻量化装配质量属性自动解析 + Belt 配合命名（`server.py` / `SolidWorksService.AssemblyWrite.cs` / `SolidWorksService.Analyze.cs` / `SolidWorksService.Assembly.cs`）**：默认配置别名补齐土耳其语 `Varsayılan` 及德/法/日/西/韩/意语，根治跨语言 `compare_assemblies` 假 `set=DIFFER`；`analyze_model(mass_properties)` 对轻量化装配体在 `GetMassProperties2` 为空时自动 `ResolveAllLightWeightComponents(false)` + `GetMassProperties()` 回退；`MateTypeName` 补齐 `10 → belt`、`12 → lock_to_sketch`。
  - **`curve_pattern` 实体阵列 `bodies` 全栈 + `ExtruThin` 基体修复 + `BeltProfileFeature` + `partial_graph`（`SolidWorksService.Features.cs` / `SolidWorksService.Analyze.cs` / `ir_schema.py` / `lowering.py` / `thin_ir_mapper.py`）**：`create_pattern(curve)` 支持 `bodies_json`（`BodyPattern=true`, Mark=256，保留驱动曲线 Mark=1）；`TryReadCurvePattern` 回读 `body_pattern`/`body_count`/`body_names`；修复 `ExtruThin` 薄壁基体被误标为 `operation="cut"`；`thin_ir_mapper` 支持 `BeltProfileFeature` 并在失败时同时落盘可直接重建的 `detail.partial_graph`。
- `v0.9.12` 跨机大装配 TXT-only 反馈 7 项高 ROI 收口（78 工具）：
  - **惯性积符号口径显式化 + 标准张量同步输出（`SolidWorksService.Analyze.cs` / `server.py`）**：`analyze_model(mass_properties)` 明确输出 `inertia_product_sign=solidworks_engineering`（`+∫xy dm`）及标准物理/ISO 张量非对角项 `tensor_Ixy`/`tensor_Ixz`/`tensor_Iyz`（取反），消除跨软件位姿裁决器符号冲突。
  - **原生 `.SLDPRT/.SLDASM` 打开失败诊断纠偏（`SolidWorksService.cs`）**：原生文件 `OpenDoc6` 失败（含瞬态 `errors=2097152`）不再误报外来格式 `LoadFile4` 或建议转 STEP，改为提示检查会话健康/锁文件或重启 SOLIDWORKS。
  - **嵌套子装配组件路径报错对齐 + `arc` 边圆心匹配（`ir_schema.py` / `resolver.py` / `SolidWorksService.Assembly.cs` / `SolidWorksService.Analyze.cs`）**：`VALIDATION_FAILED` 明确提示 `<earlier_component_node_id>/<child_runtime_name>` 及可用前缀；`COMPONENT_NOT_FOUND` 列出该子装配下实际 `Name2`；`BuildEdgeJson` 为圆弧 `arc` 输出 `center`/`axis`/`radius`，且 `circle` 锚点回退兼容 `arc` 并区分半径/轴向过滤未命中。
  - **`compare_parts(detail="faces")` 环面/锥面解析配对键（`SolidWorksService.Analyze.cs` / `server.py`）**：`BuildFaceJson` 补齐 `torus`（`center`/`axis`/`major_radius`/`minor_radius`）与 `cone`（`origin`/`axis`/`half_angle`）几何参数，`_faces_compatible` 按解析参数配对，消除 UV 接缝点漂移导致的假 `MISSING/EXTRA`。
  - **大装配 `rebuild_from_ir` 文档堆积与长耗时超时治理（`SolidWorksService.AssemblyWrite.cs` / `config.py` / `execution_client.py` / `server.py`）**：`insert_components` 自动关闭仅为插入而打开的源零件窗口；为装配 `add_mate`/`add_mates`/`insert_components`/`rebuild_model` 提升默认 `MATE_HTTP_TIMEOUT`（≥300s）；`≥20` 节点图未传 `checkpoint_path` 时自动落盘恢复断点并在失败时返回续跑路径。
  - **`Combine` 真实操作类型 + `move_copy_body` 契约补全（`SolidWorksService.Analyze.cs` / `feature-graph.schema.json`）**：`TryReadCombine` 兼容 `ICombineBodiesFeatureData.OperationType`（`0/1/2`）与 `swBodyOperationType_e`（修复 `subtract` 误判 `add`）；`feature-graph.schema.json` 补齐 `move_copy_body` 定义并校准 `right` 基准面默认拉伸法向说明。
- `v0.9.13` 高保真六项验证判据 + 装配配合细粒度比对/容差 + `set`/`origin` 原生配合锚点 + 可见窗口计数修正（78 工具）：
  - **`compare_parts` 内建六项严格判据（`verification_policy="strict_extended"`，`server.py` / `tool-schemas.json`）**：在保持默认 `"strict"` 与 `"geometry_equivalent"` 100% 向后兼容的基础上，新增 `"strict_extended"` 门禁（拓扑 EXACT + `|dV|≤1%` + `|dA|≤1%` + 主惯性对角项 `max_diag≤1%` + 惯性积 `max_prod≤1e-4 kg·m²` + 逐实体体积集合 `≤1%`），输出逐项 `six_criteria` 诊断并返回 `PASS_STRICT_EXTENDED` / `FAIL`。
  - **`compare_assemblies` 新增可配置容差与 `mate_detail="full"`（`server.py` / `tool-schemas.json`）**：新增 `pos_tol_m` / `rot_tol_rad`（默认仍为 `1e-6`）及 `mate_detail="full"`（逐配合配对并统计对齐匹配数、距离/角度值最大差与实体类型差异）。
  - **装配配合原生支持 `set`（组件级 `lock`）与 `origin`（原点）锚点（`SolidWorksService.Assembly.cs` / `ir_schema.py` / `resolver.py` / `feature-graph.schema.json`）**：`GetComponentEntityCached` 与 `SelectMateObject` 统一支持 `IComponent2`（`kind="set"`）与 `OriginProfileFeature`（`kind="origin"`，跨语言无关、零额外 RPC），`ANCHOR_KINDS_FACE` 同步扩展至 158 tokens。
  - **`list_documents` 输出 `visible` / `visible_count` 消除大装配假告警（`SolidWorksService.cs` / `server.py`）**：`OPEN_DOCUMENTS_HIGH` 改为仅统计可见窗口数，不再把装配体常驻内存的不可见引用零件误报为文档堆积。
- `v0.9.14` 草图参数化与跨基准面补尺寸专项根治（78 工具，SW2024 SP4 实机验证 Front/Top/Right/Offset 全通过）：
  - **根治 `add_dimension` / `add_sketch_constraint` 在 Top/Right/偏置面拾取失败（`SolidWorksService.Sketch.cs` / `server.py` / `tool-schemas.json`）**：改为在 2D 草图空间内按 `entity_index`（或 2D 最近线段）通过 `ISketchSegment.Select4` 直接选中，并将标注位置经 `ISketch.ModelToSketchTransform.Inverse()` 变换至 3D 模型空间再调用 `AddDimension2`；支持 `entity_index` / `entity_index2` 免坐标双实体标注与 `value=0` 保留当前几何值，消除 `AddDimension2 returned null` 与 `SEGMENT_NOT_FOUND`。
  - **`add_sketch_constraint` 新增 `fully_define` / `auto_dimension` / `concentric` / `collinear` / `fix`（`SolidWorksService.Sketch.cs`）**：封装 SolidWorks 原生 `ISketchManager.FullyDefineSketch`（几何约束 + 驱动尺寸），跨基准面一键将欠定义草图转为完全定义并回传 `sketch_status` 与 `constraint_count`。
  - **`analyze_model(sketch)` 输出草图求解状态、尺寸与约束统计（`SolidWorksService.Analyze.cs`）**：补齐 `status`（`fully_defined`/`under_defined`/`over_defined`）、`is_fully_defined`、`constraint_count`、`dimension_count`、`dimensions[]` 及每条线段的 0 基 `index`。
  - **Feature Graph IR `sketch` 节点支持参数化作者模式（`lowering.py` / `compiler.py` / `feature-graph.schema.json`）**：默认保持向后兼容的冻结坐标模式；新增可选 `constraints`、`dimensions`、`auto_dimension`、`fully_define` 及图顶层 `auto_dimension_sketches` / `fully_define_sketches` 开关。
- `v0.9.15` `submit_feature_graph` 顶层显式 `sketch_mode` 参数（纯 Python 增量，零 C# 改动，沿用 `v0.9.14` 实机验证执行层 EXE，78 工具）：
  - **`submit_feature_graph` 新增 `sketch_mode: "frozen" | "auto_dimension" | "fully_defined"`（默认 `"frozen"`）**：直接在 `tools/list` 契约中向模型暴露参数化草图模式选择——逆向复刻/TXT-only 重建默认保持 `"frozen"` 零回归，前向设计/工程图建模一键传 `sketch_mode="fully_defined"`（或 `"auto_dimension"`）即可为所有草图自动生成几何约束与驱动尺寸（单草图仍可显式豁免）。
- `v0.9.16` 蜂鸟机构与自由曲面反馈 6 项高 ROI 缺口收口（78 工具）：
  - **`revolve` 多构造线自动回读真实旋转轴 + 同步 `sketch.frame` 变换（`SolidWorksService.Analyze.cs` / `SolidWorksService.Features.cs` / `thin_ir_mapper.py` / `compiler.py`）**：`ReadRevolve` 通过 `IRevolveFeatureData2.GetAxisType()` / `Axis` 直接回读草图轴端点或外部基准轴；`thin_ir_mapper._revolve_axis` 优先采用并在歧义时输出 `candidate_axes`；编译器对自定义 `frame` 草图后的 `revolve.axis` 应用同一 2D 变换；`AXIS_NOT_FOUND` 回显草图实际线段坐标。
  - **无实体件（纯草图 / 纯曲面体）不断链（`server.py`）**：`save_analysis` 遇 0 实体件（`GetMassProperties2` 失败）不再抛错中断，正常落盘 `mass_properties=null` + `NO_SOLID_BODY`；`compare_parts` 支持纯曲面体（0 实体）按曲面拓扑 + 包围盒比对并返回 `PASS_SURFACE_ONLY` / `FAIL`。
  - **`analyze_assembly(faces/edges)` 真正生效 `offset`/`limit` 分页（`SolidWorksService.Assembly.cs`）**：修复 `ReadComponentEntities` 忽略 `limit` 的缺陷，严格分页切片并输出 `total_face_count`/`total_edge_count`、`returned_count`、`has_more`。
  - **`move_copy_body` 零位移 fail-closed 报 `MOVE_NO_EFFECT`（`SolidWorksService.Surface.cs`）**：执行前后核对实体联合包围盒，非拷贝且传入非零变换却未产生位移时直接报错，杜绝静默 no-op。
  - **`analyze_model(sketch)` 导出 B-Spline 阶数、控制点与节点向量（`SolidWorksService.Analyze.cs`）**：通过早绑定 `ICurve.GetBCurveParams5` → `ISplineParamData.GetControlPoints`/`GetKnotPoints` 输出 `order`/`dimension`/`control_points_count`/`knot_count`/`control_points`/`knots`。
- `v0.9.17` 冲刺 `v1.0.0` 前的 4 项轻量收尾（78 工具）：
  - **`save_analysis` 自动提取 `recipe.material`（`server.py`）**：从 `MaterialFolder` 特征名与 `mass_properties` 密度自动生成 `recipe.material={name, density_kg_m3, source}`，同步更新 `evidence.field_status.material="EXTRACTED"`。
  - **`analyze_assembly(faces/edges)` 支持 `space="world"`（`SolidWorksService.Assembly.cs` / `server.py` / `tool-schemas.json`）**：默认保持 `space="component"`（组件局部系），传 `space="world"` 直接返回经组件行主序变换映射后的装配空间面/边几何锚点。
  - **`compare_assemblies` 新增 `verification_policy="pose_relaxed"`（`server.py` / `tool-schemas.json`）**：对组件集、位姿与质量均严格一致的位姿锁定装配骨架输出 `verified_criteria=POSE_VERIFIED_RELAXED`（默认 `"strict"` 不变）。
  - **`server_info` 版本矩阵 + `mates` 分页 `mate_count` 口径统一（`server.py` / `SolidWorksService.Assembly.cs`）**：`server_info` 输出 `version_matrix`（`server`/`ir_schema`/`recipe_usage`/`analysis_artifact`）；`analyze_assembly(mates)` 分页时 `mate_count` 恒返回总数、当前页数另设 `returned_count`。
- `v0.10.0` 稳定里程碑收口版（冻结 78 工具 + 14 资源 + 2 模板 + 28 词汇集/158 tokens 契约，SW2024 SP4 全量 12 项实机冒烟基线 + 300/300 适配器单测 + 68/68 编译器单测全绿）：
  - **汇总 `v0.9.0–v0.9.17` 全部实战演进**：完整收口大装配（`width` / `set` / `origin` / `add_mates` / `space="world"` / `mate_detail="full"` / `pose_relaxed` / 多语言默认配置别名 / 轻化质量解析）、高保真验证（`strict_extended` 六项判据 / `PASS_SURFACE_ONLY` / 惯性积双口径 / `torus`&`cone` 解析面配对 / `recipe.material`）、参数化草图（跨基准面 `add_dimension` / `entity_index` / `FullyDefineSketch` / `sketch_mode` / B-Spline 控制点与节点向量）、逆向自动 IR（3D `HoleWzd` / `FullRound` / `from_offset` / `region_anchors` / `curve_pattern.bodies` / 多构造线 `revolve` 自动轴回读）。
  - **补齐 `README.md` 能力边界矩阵**并固化 `docs/live-smoke-baseline-v0.10.0-sw2024.json` 实机基线；沿用 `v0.9.17` 实机验证 Release 二进制（零 C# 改动，0 Interop DLLs，10 个打包文件），供全员统一升级。
- `v0.11.0` 高速 B-rep 环提取与 2.5D 哑实体/派生体半自动反特征识别（零新增顶层工具，保持 78 工具）：
  - **新增 `analyze_model(analysis_type="loops")`（`SolidWorksService.Analyze.cs`）**：单趟 STA COM 遍历实体 `IFace2 -> ILoop2 (is_outer) -> IEdge`，复用 `BuildFaceJson`/`BuildEdgeJson`（完整保留 `planar`/`normal`/`d`/`cylinder` 与 `circle`/`arc` 圆心半径），支持 `offset`/`limit` 分页与 60s 软时间预算（`budget_exceeded`/`next_offset`）。
  - **新增 `analyze_model(analysis_type="decompose_25d")`（`adapters/claude/brep_25d.py` + `server.py`）**：纯 Python 2.5D 哑实体（`SavedExtBody`/`SplitBody`/STEP 导入件）半自动反特征器，自动识别主拉伸轴（`z→front`/`y→top`/`x→right`）与 2.5D 覆盖率（`axis_coverage_ratio`），按端面高程分层生成 `mid_plane` 凸台切片、轴向通孔/盲孔与正交横孔切除，并经 `pycompiler.ir_schema.validate` 校验输出可直接送入 `submit_feature_graph` 的 `ir_draft`。
- `v0.12.0` STEP 逆向原生特征树统一底座（Phase 0 + Phase 1 + 2.5D 深化，79 个 MCP 工具）：
  - **新增 `recognize_features`（`SolidWorksService.FeatureWorks.cs`）**：FeatureWorks 晚绑定 COM 薄适配（零 `SolidWorks.Interop.fworks.dll` 打包依赖，自动尝试 `LoadAddIn(fworks.dll)`，默认 `add_constraints=true` 且禁用 `allow_fail_creation` 失败关闭，强制回读实际原生特征/残留导入体/错误特征）。
  - **深化 `brep_25d.py` & `ReadFaceLoops`**：支持非圆内腔（矩形/多边形/腰形槽）通槽与盲腔识别及同轮廓相邻凸台切片自动合并、圆角/倒角过渡面检测与 `face_accounting`（`explained`/`transition`/`unexplained` 逐面解释统计）、多实体 `body_index` 逐体独立拆解。
  - **新增 `cad-planner/step_reverse/`（Phase 0 验证框架）**：统一 `Observation / Hypothesis / Operation` 与 `mechdog.step-reverse-report/1` 报告模型、自生成 STEP 基准语料（`corpus.py`）以及 Gate D/E/F 验证器（原生树审计 + 关键尺寸扰动恢复可编辑性测试 + 保存关闭重载验证）。
- `v0.12.1` SW2026 双份实战反馈质量加固版（79 个 MCP 工具）：
  - **`brep_25d.py` 轮廓闭合性门禁与显式降级**：对非圆 2D 轮廓执行端点连通度闭合校验，禁止含相贯 `spline` 边或断点未闭合的开口轮廓进入 `ir_draft`；存在 `unsupported_edge_count > 0` 或 `open_loops` 时强制将 `status` 降级为 `PARTIAL` / `UNSUPPORTED_GEOMETRY` 并输出 `open_loops` 与诊断告警；偏置草图自动携带规范 `frame`。
  - **修正 `swMateType_e = 10` 为 `"gear"` 并补全全枚举（`SolidWorksService.Assembly.cs`）**：修复 `case 10` 曾被误标为 `"belt"` 的缺陷，一次性补全 `cam_follower`/`rack_pinion`/`screw`/`linear_coupler`/`universal_joint`/`slider`/`magnetic` 翻译，消灭 `unknown_10`。
  - **IR + `lowering` + `compiler` 补齐 `surface_revolve`**：纳入 `SURFACE_PRODUCERS` 与 `FEATURE_PRODUCERS`，打通薄壁回转曲面（`surface_revolve` → `thicken`）IR 链路。
  - **合规与透明度加固**：`save_body_as_part` 回执附带 `DUMB_SOLID_COMPLIANCE_RISK` 提示；`compare_assemblies` 输出 `fixed_state` 对比（`A: Xfixed/Yfloat vs B: Xfixed/Yfloat`）；`save_analysis` 装配组件显式标注 `rotation_order: "column_major"`；`SolidWorksService.Analyze.cs` 隐式 2 点样条回退采样由 `9` 提升至 `33` 点。

上述修改已通过全量离线测试（含 `test_schema_contract.py`）。历史跨版本核心能力已在三版本验证；12 项实机冒烟基线已在 **SolidWorks 2024 SP4** 与 **SolidWorks 2026 SP0** 全量 **12/12 PASS**，**SolidWorks 2025 SP5** 详见 `docs/LIVE_SMOKE_BASELINE.md` 待复测项。`v0.12.1`（79 个 MCP 工具）离线契约 **79 工具 + 14 资源 + 2 模板 + VERSION=0.12.1 同步**，Release 校验清单同时包含执行层 ZIP 与 `execution/MCP_Solidworks_Mechdog.exe` 单文件 SHA-256。预编译 Release 的 `SHA256SUMS.txt` 仅对随附二进制有效（源码自编译因构建路径不同哈希会变化）；若处于代理缓存环境，建议通过 GitHub API `releases/assets/<asset_id>` 下载校验资产，版本查询以 `/tags` 或 `/releases` 列表为准。

2026-12-06，`v0.1.0` 已在 SolidWorks 2024 SP4 上通过新零件、文档比较、索引边圆角、装配批量写入、up_to_body、圆形几何阵列、抽壳和 15 实例输送机只读实机回归。

输送机隔离副本完成 15/15 组件对账，读回 11 个 `ReferencePattern`、14 个 lightweight 和 1 个真正 suppressed；分析响应正确区分 PART／ASSEMBLY。排除真正抑制的未来版本 `Part 1-1` 后，其余 14 个实例的独立期望体积为 `0.0003536155 m³`，装配读回 `0.000353616 m³`，对账通过。完整特征树读取存在约 120 秒的性能边界；PathMate 创建、component_pattern 和 curve_pattern 等缺口仍未开放。thin revolve／thin extrude 属于 `v0.1.0` 的发布缺口，后续开发分支的验证不改写该 Release 的既有范围。

## 架构

```text
WorkBuddy / MCP Host
  → Python MCP Adapter
  → Feature Graph IR + deterministic pycompiler
  → C# .NET 4.8 REST execution service
  → single STA thread → SolidWorks COM
```

只有 C# 执行层接触 SolidWorks COM。编译器是确定性代码，不包含第二次 LLM 推理。

## 环境要求

- Windows 与可用的 SolidWorks 安装。
- .NET Framework 4.8、Visual Studio 2022/MSBuild。
- NuGet CLI：执行层使用旧式 `packages.config`，干净环境需先还原依赖；仅运行 MSBuild `-restore` 不会还原这些包。
- Python 3.9+；推荐为分叉建立独立虚拟环境。
- 支持 MCP stdio 的客户端。

## 安装与构建

### 方式 A（推荐，免 VS2022 构建）：直接使用自包含 Release 执行层 ZIP

1. 获取源码（`git clone` 受限时可用 tarball 备选）：
   ```powershell
   git clone https://github.com/wudahua/MCP_Solidworks_Mechdog.git
   # 网络受限时备选 tarball 下载：
   # Invoke-WebRequest https://codeload.github.com/wudahua/MCP_Solidworks_Mechdog/tar.gz/refs/heads/main -OutFile mechdog.tar.gz
   # tar -xzf mechdog.tar.gz
   ```
2. 创建 Python 虚拟环境并安装依赖：
   ```powershell
   python -m venv .venv
   & .\.venv\Scripts\python.exe -m pip install -r .\adapters\claude\requirements.txt
   ```
3. 从 GitHub Releases 下载对应版本的 `MCP_Solidworks_Mechdog-vX.Y.Z-execution.zip`（自 `v0.1.3` 起已随附全部 8 个 NuGet 运行时 DLL，**不含** `SolidWorks.Interop.*.dll`，启动时自动动态解析本机 SW2024 / SW2026 等版本的 interop）。
   - 将 ZIP 内 `execution/` 目录中的全部文件解压到 `execution\solidworks\SolidworksExecution\bin\Release\`。
   - **升级注意**：若该目录中存在旧版本残留的 `SolidWorks.Interop.*.dll`，请先删除，以免 .NET 优先加载旧副本触发 `HRESULT 0x80131040` 并跳过动态解析器。
4. **一键安全升级（`v0.5.5+`，推荐用于 SW2024 / SW2025 / SW2026 多机同步）**：
   ```powershell
   powershell -ExecutionPolicy Bypass -File .\scripts\upgrade_mechdog.ps1
   # 指定版本或跳过 git pull：
   # powershell -ExecutionPolicy Bypass -File .\scripts\upgrade_mechdog.ps1 -Version v0.5.5 -SkipGitPull
   ```
   脚本会自动停止旧执行层、拉取最新源码、下载对应 Release ZIP 与 `SHA256SUMS.txt`、强校验 ZIP 与 `MCP_Solidworks_Mechdog.exe` SHA-256、清理残留 `SolidWorks.Interop.*.dll` 并运行 `cad_doctor.py` 自检。

### 方式 B：从源码自行构建

在仓库根目录执行：

```powershell
python -m venv .venv
& .\.venv\Scripts\python.exe -m pip install -r .\adapters\claude\requirements.txt

# packages.config 必须先由 NuGet CLI 还原；没有 nuget 时可从官方地址下载：
New-Item -ItemType Directory -Force .\.tools | Out-Null
Invoke-WebRequest https://dist.nuget.org/win-x86-commandline/latest/nuget.exe -OutFile .\.tools\nuget.exe
& .\.tools\nuget.exe restore .\execution\solidworks\SolidworksExecution.sln -PackagesDirectory .\execution\solidworks\packages

# 自动定位 Community / Professional / BuildTools，不限定 Community 路径：
$vswhere = "${env:ProgramFiles(x86)}\Microsoft Visual Studio\Installer\vswhere.exe"
$msbuild = & $vswhere -latest -products * -requires Microsoft.Component.MSBuild -find MSBuild\**\Bin\MSBuild.exe | Select-Object -First 1
if (-not $msbuild) { throw "MSBuild not found; install Visual Studio 2022 Build Tools." }
& $msbuild .\execution\solidworks\SolidworksExecution.sln /t:Build /p:Configuration=Release '-p:Platform=Any CPU'
```

若 SolidWorks 不在默认目录，构建前设置 `$env:SOLIDWORKS_INSTALL_DIR`，例如 `D:\Program Files\SOLIDWORKS Corp\SOLIDWORKS`。若所用 PyPI 镜像尚未同步 MCP SDK 2.x，可在确认网络与组织策略允许后，对上述 pip 安装命令追加 `--index-url https://pypi.org/simple`；这不是对所有镜像可用性的预设。默认运行 Release EXE，`EXECUTION_EXE_PATH` 只用于显式覆盖。

## 环境体检与一键注册（推荐）

安装完成后，可直接运行只读体检脚本和一键注册脚本（默认写入 `MECHDOG_MCP_DISCOVERY=search`，保留原有其他 MCP 服务并自动生成 `.bak-*` 备份）：

```powershell
# 1. 只读环境体检（支持 --json）
.\.venv\Scripts\python.exe .\scripts\cad_doctor.py

# 2. 预览将写入的 MCP 客户端配置（不写盘）
.\scripts\register_mcp.ps1 -DryRun

# 3. 正式注册到 WorkBuddy / Cursor / Claude / Codex（默认 search 5 工具模式；可改 -Discovery full）
.\scripts\register_mcp.ps1 -RunDoctor
```

## WorkBuddy 手动注册

如需手工配置，可在 `~/.workbuddy/mcp.json` 的 `mcpServers` 中合并以下条目，不要覆盖其他服务：

```json
"MCP_Solidworks_Mechdog": {
  "command": "D:\\MCP_Solidworks_Mechdog\\MCP_Solidworks_Mechdog\\.venv\\Scripts\\python.exe",
  "args": [
    "D:\\MCP_Solidworks_Mechdog\\MCP_Solidworks_Mechdog\\adapters\\claude\\server.py"
  ],
  "cwd": "D:\\MCP_Solidworks_Mechdog\\MCP_Solidworks_Mechdog\\adapters\\claude",
  "env": {
    "PYTHONIOENCODING": "utf-8",
    "PYTHONUTF8": "1",
    "EXECUTION_BASE_URL": "http://localhost:5001",
    "EXECUTION_EXE_PATH": "D:\\MCP_Solidworks_Mechdog\\MCP_Solidworks_Mechdog\\execution\\solidworks\\SolidworksExecution\\bin\\Release\\MCP_Solidworks_Mechdog.exe"
  }
}
```

修改配置后，在 WorkBuddy 的连接器管理页面打开“自定义连接器”，对 `MCP_Solidworks_Mechdog` 点击“信任”。修改 `server.py` 后需要重新连接，MCP adapter 不支持热重载。

## 离线验证

```powershell
# 一键运行全部适配器单元与契约测试（含 Stage 0–4 与 S1–S4，共 109 项）：
& .\.venv\Scripts\python.exe -m unittest discover -s .\adapters\claude\tests -v

# 编译器、IR 与 MCP/图纸契约同步检查：
& .\.venv\Scripts\python.exe .\compiler\solidworks\pycompiler\tests\test_compiler.py
& .\.venv\Scripts\python.exe .\compiler\solidworks\pycompiler\tests\test_ir_schema_contract.py
& .\.venv\Scripts\python.exe .\cad-planner\drawing\tests\test_draw_contract.py
& .\.venv\Scripts\python.exe .\adapters\claude\tests\test_schema_contract.py
```

离线测试通过不代表 SolidWorks COM 行为已验证；真实几何操作仍必须在目标 SolidWorks 版本上回归。

## Release 策略

- 首个正式 Release 为 `v0.1.0`，在 C# 构建和首轮回归通过后发布。
- 不是每个 commit 都发布；只有经过测试、可安装、可回滚的版本才发布。
- 修复递增 patch，新增兼容能力递增 minor，破坏性契约变更递增 major。
- Release 必须附构建产物、SHA-256、测试报告、已知限制和回滚说明。

## License

Original upstream code: Copyright © 2025–2026 Çağatay Bakan.

This fork remains licensed under the [GNU Affero General Public License v3.0](./LICENSE). See the upstream `CLA.md` only for contributions submitted back to the original project. SolidWorks interop assemblies and other third-party components retain their own licenses and redistribution terms.
