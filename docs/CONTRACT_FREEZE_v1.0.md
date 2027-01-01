# MCP_Solidworks_Mechdog v1.0 契约冻结清单

> 基线版本：`v0.36.1`（2027-01-01，面向 `v1.0.0` 正式冻结）  
> 权威校验源：`execution/solidworks/contracts/tool-schemas.json`、`adapters/claude/server.py`、`compiler/solidworks/pycompiler/ir_schema.py`（受 `test_schema_contract.py` 与 73 项离线门禁 + CrossCAD-IR L1 `58/58` 强制守护）

---

## 1. 公开 MCP 工具清单（共 85 个）

> `MECHDOG_MCP_DISCOVERY=search` 模式下默认仅置顶暴露 5 个核心发现/入口工具（节省约 94.9% 上下文 Token）；`full` 模式完整暴露以下全部 85 个公开工具。

| 领域 | 数量 | 工具名 |
| --- | ---: | --- |
| 服务健康、文档与视图 | 12 | `server_info`, `list_documents`, `open_new_part`, `open_new_assembly`, `open_document`, `activate_document`, `close_document`, `save_document`, `ensure_ready`, `verify_state`, `capture_view`, `get_operation_status` |
| 2D/3D 草图与曲线 | 10 | `create_sketch`, `exit_sketch`, `edit_sketch`, `delete_sketch_entity`, `add_sketch_entity`, `add_sketch_entities`, `add_sketch_constraint`, `add_dimension`, `create_3d_sketch`, `add_3d_sketch_entity` |
| 基准几何与核心实体特征 | 10 | `add_reference_geometry`, `create_helix`, `extrude_feature`, `create_hole_wizard`, `create_rib`, `add_edge_feature`, `shell_feature`, `create_pattern`, `set_part_material`, `set_body_appearance` |
| 特征编辑与多体/曲面 | 7 | `modify_dimension`, `edit_feature`, `delete_feature`, `surface_feature`, `surface_finish_feature`, `save_body_as_part`, `get_selection` |
| 钣金特征 | 1 | `sheet_metal_feature` |
| 装配体与配合 | 10 | `analyze_assembly`, `insert_component`, `insert_components`, `create_component_pattern`, `set_component_transform`, `set_component_fixed`, `add_mate`, `add_mates`, `compare_assemblies`, `set_component_appearance` |
| 装配高级特征 | 1 | `create_belt_chain` |
| 分析、STEP 逆向与识别 | 4 | `analyze_model`, `recognize_features`, `step_to_sldprt`, `compute_cost_report` |
| Feature Graph IR 与验证 | 8 | `get_recipe`, `validate_ir`, `attach_ir`, `save_analysis`, `rebuild_from_ir`, `submit_feature_graph`, `compare_parts`, `validate_part_reconstruction` |
| 持久引用、证据与修复 | 8 | `capture_reference_evidence`, `build_reference_request`, `resolve_durable_reference`, `run_bounded_repair`, `get_capability_registry`, `compile_evidence_context`, `build_run_record`, `compare_replay_runs` |
| 工程图（兼容冻结，新功能归 AssetMate） | 12 | `create_drawing`, `add_drawing_view`, `add_flat_pattern_view`, `add_drawing_dimension`, `auto_dimension_drawing`, `auto_center_marks`, `add_hole_callout`, `add_section_view`, `analyze_drawing`, `analyze_slddrw_test`, `build_drawing_evidence`, `validate_drawing_evidence` |
| 导出 | 2 | `export_document`, `batch_export` |
| **合计** | **85** | 与 `execution/solidworks/contracts/tool-schemas.json` 严格一一对应 |

---

## 2. MCP 资源、模板与内置 Prompt 契约（15 静态资源 + 2 模板 + 1 Prompt）

### 2.1 静态资源（15 个）

- **IR 配方索引与分节（12 个）**：
  - `recipe://usage/index`
  - `recipe://usage/contract`
  - `recipe://usage/canonicalization`
  - `recipe://usage/forward`
  - `recipe://usage/mapping`
  - `recipe://usage/mapping_part`
  - `recipe://usage/mapping_sheet_metal`
  - `recipe://usage/mapping_assembly`
  - `recipe://usage/verification`
  - `recipe://usage/reverse`
  - `recipe://usage/coverage`
  - `recipe://usage/acceptance_sop`
- **子技能索引（1 个）**：`recipe://subskill/index`
- **Schema 契约（2 个）**：
  - `schema://feature-graph`
  - `schema://analysis-artifact`

### 2.2 资源模板（2 个）

- `recipe://usage/{section}`
- `recipe://subskill/{name}`

### 2.3 内置 MCP Prompt（1 个）

- `reverse_engineer_sop(source_path, tier, replay_clean, allow_com_fallback)`：薄壳读取 `recipe://usage/acceptance_sop`（单一事实来源），锁定 `tier`（`default`|`strict`）、`replay_clean` 与 `allow_com_fallback` 开关，输出完整 SOLIDWORKS 原生参数化逆向、可编辑性、`final_reload` 与强绑 `CrossCAD-IR` Layer 1 导出验收工作流。

---

## 3. Feature Graph IR 与 CrossCAD-IR v1.4.3 对齐规范

### 3.1 外部与交换协议支持

| 协议 / Schema | 状态 | 说明 |
| --- | --- | --- |
| `crosscad-ir/1.4` | **完整支持（默认导出 `1.2`）** | `Profile 1.4.0` 40 节点 `frozen`（含 `cosmetic_thread`、`hole.thread`、`hole.points[]`、`driving_radius`、`sketch.ref.attach`）；`crosscad-ir@v1.4.3` 上线 Phase 8 草图设计意图契约（`eid`/`hybrid`/`constraints`/`dimensions`/`intent_summary` 与满配 `verify_export(..., strict_intent=True)`）；`server_info.crosscad.export_default: "1.2"`，显式传 `profile="1.4"` 导出 1.4；`profiles_supported: ["1.4", "1.3", "1.2", "1.1", "1.0"]` |
| `crosscad-ir/1.3` / `1.2` / `1.1` / `1.0` | **兼容导入 / 按需导出** | 自动规范化至内部编译表示；`1.2+` 必须显式声明 `extrude_direction_basis`（推荐 `"sketch_frame"`），严格禁用 Layer 1 拓扑下标与伪造零锚点 |
| `crosscad-package/1` | **完整支持** | 支持 `entry` / `root` / `ir_file` 解包、`parts/*.ir.json` `doc_registry` 闭包与 `baseline.json` 对照 |
| `crosscad-evidence/1` | **完整支持** | L3 实机证据校验（`final_reload` 强制门禁，CRLF→LF 归一化 SHA-256；含 PR #38 可选 `assembly_metrics` 扩展） |
| `crosscad-edit-trial/1` | **完整支持** | 兼容 `/0`：L4 无状态/原位参数改参回执协议 |
| `creo-analysis/1` | **兼容导入** | 支持多文档包解包与 `source.doc_key` 引用 |
| `creo-ir/1.0` | **已移除（拒收）** | Fail-closed 报错引导升级至 `crosscad-ir/1.4` |

### 3.2 `ir_schema.py` 核心词表统计

| 词表集合 | 数量 | 代表值 |
| --- | ---: | --- |
| `NODE_TYPES` | 55 | 含 50 个 `FEATURE_PRODUCERS`（较 `v0.34.0` 新增 `scale`、`cosmetic_thread`）+ `sketch`、`sketch_3d`、`helix`、`component`、`mate` |
| `SURFACE_PRODUCERS` | 20 | `surface_extrude`、`surface_revolve`、`surface_loft`、`surface_sweep`、`surface_boundary`、`surface_fill`、`surface_offset`、`surface_extend`、`surface_planar`、`trim_surface`、`untrim_surface`、`knit_surface`、`split_line`、`delete_face`、`var_fillet` 等 |
| `BODY_PRODUCERS` | 6 | `box`, `extrude`, `revolve`, `sweep`, `split_body`, `move_copy_body` |
| `ASSEMBLY_NODE_TYPES` | 4 | `component`, `mate`, `component_pattern`, `belt_chain` |
| `MATE_TYPES` | 11 | `coincident`, `concentric`, `parallel`, `perpendicular`, `tangent`, `distance`, `angle`, `lock`, `width`, `gear`, `screw` |
| `MATE_ALIGNMENTS` | 3 | `aligned`, `anti_aligned`, `closest` |
| `ANCHOR_KINDS` | 10 | `plane`, `cylinder`, `cone`, `sphere`, `swept_surface`, `datum_plane`, `origin`, `set`, `circle`, `line` |
| `PROFILE_KINDS` | 10 | `line`, `arc`, `arc_3point`, `circle`, `ellipse`, `rectangle`, `slot`, `slot_arc`, `spline`, `point` |
| `SKETCH_3D_PROFILE_KINDS` | 4 | `line`, `arc_3point`, `spline`, `point` |
| `EXTRUDE_ENDS` | 8 | `blind`, `mid_plane`, `through_all`, `through_all_both`, `up_to_next`, `up_to_surface`, `offset_from_surface`, `up_to_body` |
| `EXTRUDE_ENDS_DIR2` | 3 | `blind`, `through_all`, `up_to_next` |
| `LOFT_TANGENCY_TYPES` | 8 | `none`, `normal_to_profile`, `tangent`, `curvature`, `g1`, `g2`, `direction_vector`, `default` |
| `EDGE_FLANGE_POSITIONS` | 5 | `material_inside`, `material_outside`, `bend_outside`, `centerline`, `bend_sharp` |
| `BEND_POSITIONS` | 4 | `material_inside`, `material_outside`, `centerline`, `bend_outside` |
| `HEM_TYPES` | 4 | `closed`, `open`, `rolled`, `tear_drop` |
| `THIN_TYPES` | 4 | `one_direction`, `opposite_direction`, `mid_plane`, `two_direction` |
| `COMBINE_TYPES` | 3 | `add`, `subtract`, `common` |
| `SKETCH_MODES` | 7 | `frozen`, `auto_dimension`, `fully_defined`, `hybrid`, `design_intent`, `geometry_first`, `profile_only` |
| `FILLET_POLICIES` | 3 | `legacy`, `strict`, `verified` |
| `EXTRUDE_DIRECTION_BASES` | 2 | `sketch_frame`, `canonical_datum` |
| `DATUMS` | 3 | `front`, `top`, `right` |

### 3.3 PR #25 / PR #38 / PR #40 互通语义定案（`v0.33.1–v0.34.0`）

- **CrossCAD `rib` 节点**：导入时自动将 `symmetric` 映射为 `two_sided`，且除显式 `mode="from_side"` 外默认 `is_norm_to_sketch=true`。
- **单侧 `mate(mate_type="lock")`**：`sides=[{component, kind="component"}]` 自动提升为目标组件 `fixed=true`，编译期记为 `grounded_via_component_fixed`（零冗余配合操作）。
- **`cylinder` 锚点双阶段解析**：优先 Pass 1 柱面点匹配（`|dist(near, axis) - R| <= tol`）；未命中时进入 Pass 2 严格唯一轴心点匹配（`dist(near, axis) <= tol` + 轴向 bbox 包络校验），多同轴异径面仍 fail-closed 返回 `REFERENCE_AMBIGUOUS`。
- **`assembly_metrics` 对齐（PR #38，`v0.34.0`）**：`evaluate_crosscad_rebuild.py` 提供 `to_crosscad_evidence_assembly_metrics()`，输出规范键 `component_pose_errors` / `constraint_summary` / `part_sha256_map` 并接入 `crosscad_evidence.build_evidence_payload()`。
- **原点 `datum_plane` 法向推导与嵌套子装配 ID 映射（PR #40，`v0.34.0`）**：`ir_schema.py` 支持从原点 `datum_plane` 锚点单位法向 `dir` 推导 `front`/`top`/`right`；`compiler.py` 在子装配缓存中记录 `{child_ir_node_id: runtime_Name2}` 并自动翻译跨层级引用。
- **`Profile 1.4` 关联与螺纹原语（`v0.34.6`–`v0.35.2`）**：支持 `cosmetic_thread` / `hole.thread` / `hole.points[]` / `driving_radius` / `sketch.ref.attach` 与 `lock_arc_polar` / `anchor_to_ref_point`，并完成 `SolidWorksService.Analyze.cs`、`thin_ir_mapper.py` 与 `crosscad_export.py` 自动化逆向导出关联闭包（盲端缺 `start_face` 严格 fail-closed）。
- **异密度主惯量 $I/\rho$ 归一化（`v0.34.6` / `v0.35.2`）**：`compare_parts` `strict_extended` 与 `scripts/evaluate_crosscad_rebuild.py` 在存在正密度时自动按 $I/\rho$ 归一比对主惯量，消除跨 CAD 不同默认密度导致的误报。
- **混合树 `BaseBody`/`MBimport` fail-closed 与 `downstream_ir_draft` 诊断**：主判定严守 `ir.graph = null` / `verification.status = "failed"`；`_IGNORED_TYPES` 与 `_is_ignored_feature_type` 兼容 SW2026 系统文件夹（`FeatSurfaceBodyFolder`、`FeatSolidBodyFolder`、`RefAxisFtrFolder`、`RefPlaneFtrFolder`、`FeatGraphicsBodyFolder`、`ProfileFtrFolder`、`CurveFtrFolder` 及保守 `*BodyFolder` / `*FtrFolder` 后缀），且草稿生成失败时显式写入 `downstream_ir_draft_error`（严禁静默吞异常）。
- **`CrossCAD-IR v1.4.1` 四核 Phase 6（`v0.35.3`）**：[PR #108](https://github.com/wudahua/CrossCAD-IR/pull/108)（已合入 `13a1d03`）完成 `freecad -> solidworks` 2/2 L3 `final_reload` `PASS_CORE_STRICT` + 真跨端无状态 L4（`freecad_assoc_curved_bracket_v14` `arc_radius 65 → 75 mm`，`task_satisfied`）。

---

## 4. `.mechdog/` 工件与 `checkpoint v2` 契约

- 默认工件目录：**`.mechdog/`**（历史 `.solidpilot/` 仅作只读回退，新写入一律落入 `.mechdog/`）。
- `save_analysis` 顶层契约：`schema://analysis-artifact`（`ir.graph`、`features`、`sketch`、`region_anchors`、基准质量属性、显式 `precision=12`）。
- `checkpoint v2`：节点级持久化状态记录（`COMPLETED`/`FAILED`、回执 ID、特征/组件 runtime 名、输入哈希），配合执行层 512 槽 `RUNNING`-safe 回执池实现幂等断点续跑。

---

## 5. SemVer v1.0 冻结与弃用策略

1. **Patch（`1.0.x`）**：仅修复缺陷、性能优化、文档与跨版本 SW 兼容性问题，绝不移除/重命名公开工具或破坏必填参数语义。
2. **Minor（`1.x.0`）**：允许新增可选参数、新增工具、新增 IR 节点或扩展词表，保持向后兼容。
3. **弃用周期（Deprecation Policy）**：任何待移除或重命名的公开工具/参数/字段，必须先标记 `deprecated` 并在 `CHANGELOG`/工具描述中说明替代项，**至少保留 1 个完整 minor 版本周期**后方可在下一个 Major（`2.0.0`）移除。
4. **Major（`2.0.0`）**：仅在发生不兼容的 Schema、工具签名或协议重构时递增。
5. **契约守护**：所有公开工具、资源、模板与 IR 词表变更必须同步更新 `execution/solidworks/contracts/tool-schemas.json` 并通过 `test_schema_contract.py` 与 `scripts/crosscad_offline_gate.py`（73/73，含 CrossCAD-IR L1 `58/58`）。
