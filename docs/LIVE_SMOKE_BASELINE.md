# MCP_Solidworks_Mechdog 跨版本 24 项实机冒烟测试基线（`v0.33.1`）

本基线对应官方实机冒烟脚本 `scripts/live_smoke_suite.py`（`T1`–`T24` 共 **24 项**）与一键离线门禁脚本 `scripts/crosscad_offline_gate.py`（**57 项**含 R9 工作树零污染校验），用于在 **SolidWorks 2024 SP4 / 2025 SP5 / 2026 SP0** 实机上捕获离线单测无法覆盖的 COM/API 回归。

## 1. 标准执行命令

```powershell
# 1) 一键离线全量门禁（57 项：单测 + 编译器 + 三套契约 + 历代专项 + PR #3 8 套专项 + v0.33.0 工业 STEP 专项 + PR #25 CATIA 互通专项 + R9 工作树零污染）
.venv\Scripts\python.exe scripts\crosscad_offline_gate.py --json-out offline_gate_report.json

# 2) 确保 SolidWorks 已启动（或允许 ensure_ready 自动冷启动），运行 24 项真机冒烟
.venv\Scripts\python.exe scripts\live_smoke_suite.py --json-out docs\live-smoke-baseline-v0.33.1-sw2024.json

# 仅跑指定用例（例如最新扩充的 T20-T24 护城河项）
.venv\Scripts\python.exe scripts\live_smoke_suite.py --only T20,T21,T22,T23,T24
```

> 离线契约与单测基线（`v0.33.1`，2026-12-28 实测全绿）：
> - `scripts/crosscad_offline_gate.py`：**57 / 57 PASS**（含 `worktree_clean_after_tests`、PR #3 全部 8 套专项、PR #4 消费端回归、`test_v0330_step_industrial_fixes`、`test_v0340_pr25_catia_interop`、AST 未定义全局名扫描与 CrossCAD-IR L1 子进程合规测试）
> - `adapters/claude/tests/test_schema_contract.py`：**85 工具 / 14 资源 + 2 模板 / `VERSION=0.33.1` / `find_doc_drift()` 自动枚举门禁全绿**
> - `compiler/solidworks/pycompiler/tests/test_ir_schema_contract.py`：**28 词表组 / 220 词元同步**
> - `cad-planner/drawing/tests/test_draw_contract.py`：**10 组 / 37 词元同步**

---

## 2. 跨版本 24 项冒烟矩阵

| 编号 | 用例名 | 核心覆盖能力 | SW2024 SP4 (`32.4.0`, **`v0.27.0`**) | SW2025 SP5 (`33.5.0`) | SW2026 SP0 (`34.0.0`) | 备注 / 跨版本差异 |
|---|---|---|---|---|---|---|
| **T1** | `split_body` | `surface_finish_feature(split_body)` 实体分割 | ✅ PASS (`6.18s`, 2 bodies) | 历史验证 PASS | ✅ PASS (`v0.18.3`) | 高精度 12 位体积/面积回读 |
| **T2** | `convert_to_sheet_metal` | `sheet_metal_feature(convert_to_sheet_metal)` 实体转钣金 | ✅ PASS (`7.05s`, 4 bends) | 历史验证 PASS | ✅ PASS (`v0.18.3`) | `v0.5.6` 起已开放 |
| **T3** | `miter_flange` | `sheet_metal_feature(miter_flange)` 斜接法兰 | ✅ PASS (`8.13s`) | 历史验证 PASS | ✅ PASS (`v0.18.3`) | — |
| **T4** | `closed_corner` | `sheet_metal_feature(closed_corner)` 闭合角 | ✅ PASS (`12.03s`) | 历史验证 PASS | ✅ PASS (`v0.18.3`) | — |
| **T5** | `arc_mid_and_hint` | 弧边真实中点 + 圆角失败诊断快照 | ✅ PASS (`4.4s`, `dist=0.0m`) | 待复测 | ✅ PASS (`v0.18.3`, `dist=0.0m`) | `v0.17.4` 含 `curve_type=3004` 弦中点投影防护 |
| **T6** | `rectangle_cx_cy_revolve` | `rectangle(cx,cy)` 中心点 + 旋转体积精度 | ✅ PASS (`5.03s`, `err=0.0%`) | 历史验证 PASS | ✅ PASS (`v0.18.3`) | — |
| **T7** | `front_offset_auto_compensation` | 偏移基准面无 `frame` 草图轴翻转自动补偿 | ✅ PASS (`7.43s`, `err=0.0%`) | 待复测 | ✅ PASS (`v0.18.3`, `err=0.0%`) | — |
| **T8** | `chunked_analyze_and_discard` | 分页分析 + 失败丢弃文档（`discard_on_failure=True`） | ✅ PASS (`5.28s`, 11 faces) | 待复测 | ✅ PASS (`v0.18.3`) | — |
| **T9** | `assembly_gram_schmidt_and_pattern` | 装配体矩阵正交化 + 零部件阵列 | ✅ PASS (`15.93s`, 2 comps) | 待复测 | ✅ PASS (`v0.18.3`) | — |
| **T10** | `ir_face_loop_outer_fillet` | IR `edge_conditions(face, loop="outer")` + `propagate_tangent=False` | ✅ PASS (`8.26s`, 2 holes intact) | 待复测 | ✅ PASS (`v0.18.3`) | — |
| **T11** | `edges_length_zero_com` | `analyze_model(edges)` 直线/闭圆 `length` 零额外 COM + 热缓存 | ✅ PASS (`0.06s`, 16L+2C) | 待复测 | ✅ PASS (`v0.18.3`) | 热缓存 ~40× 提速 |
| **T12** | `feature_map_pagination` | `analyze_model(feature_map, offset/limit)` 分页与 `created_faces` 契约 | ✅ PASS (`0.91s`, 9 feats, 11 faces) | 待复测 | ✅ PASS (`v0.18.3`) | 含首特征 M4 与 `created_faces[].area` 9 位精度 |
| **T13** | `target_bodies_multibody_cut` | **`v0.20.2` 多实体切除 Feature Scope（`Mark=8` + `UseAutoSelect=false`）** | ✅ PASS (`9.61s`, `[6.4e-6, 8e-6]`) | 待测 | 待测 | 切槽跨越双实体但仅切除目标实体 |
| **T14** | `kernel_coincidence_congruence` | **`v0.21.0` `IBody2.GetCoincidenceTransform2` 内核全等判据** | ✅ PASS (`8.82s`, `CONGRUENT 1/1`) | 待测 | 待测 | 拉伸圆柱 vs 旋转圆柱 `identity=true` |
| **T15** | `step_to_sldprt_l5_roundtrip` | **`v0.22.0` `step_to_sldprt` L5 全链路回环（Gate D/E/F）** | ✅ PASS (`18.37s`, `L5`, `dV=0.0000%`) | 待测 | 待测 | `PASS_STRICT_EXTENDED`, `native=4, imported=0` |
| **T16** | `batched_assembly_and_quad_view` | **`v0.23.0` 连续组件批下推（`exec_calls=1`）+ 四视图视觉自检** | ✅ PASS (`13.34s`, `1 call, 4 imgs`) | 待测 | 待测 | 4 件单次 `insert_components` + `views="quad"` |
| **T17** | `tilted_plane_conic_boundary_surface` | **`v0.26.1/v0.26.3` 倾斜基准面（`CreatePlaneFixed2` + `support_kind="ref_plane"`）+ NURBS 双向边界曲面** | ✅ PASS (`5.48s`, `ref_plane`, 1 sheet) | 待测 | 待测 | 覆盖二次曲线/样式样条与倾斜构造面逆向闭环 |
| **T18** | `circular_surface_sweep_and_extend_edge_anchor` | **`v0.26.2/v0.26.4` 3D 草图曲面拉伸拔模 + 边锚点 `surface_extend` + 圆形轮廓 `surface_sweep`** | ✅ PASS (`4.41s`, 4/4 nodes, 2 sheets) | 待测 | 待测 | 覆盖 `InsertSweepSurface3` 与精确边锚点延伸 |
| **T19** | `intersection_split_delete_face_and_chained_knit` | **`v0.26.5` 相交分割线（`Mark=32/16`）+ 非平面删面 + `GetFeatures()` 链式缝合 + `delete_body` 清理** | ✅ PASS (`13.88s`, 13/13 nodes, 1 sheet/3 faces) | 待测 | 待测 | 覆盖 `InsertSplitLineIntersect(1)` 与原地更名体历史追踪 |
| **T20** | `native_trim_surface_polarity_keep_and_remove` | **`v0.27.0` 原生 `PostTrimSurface`（`IBody2.Select2` `Mark=2`）正反极性裁剪** | ✅ PASS (`12.07s`, `30.0 / 70.0 cm²`) | 待测 | 待测 | `keep` 与 `remove` 均生成原生 `曲面-剪裁1`（严禁退化删面） |
| **T21** | `hybrid_solid_sheet_index_parity_and_offset` | **`v0.27.0` 混合实体+片体 `ReadFaces`/`ReadEdges` 索引一致性与片体偏置** | ✅ PASS (`7.5s`, `8F/20E, 1+2 bodies`) | 待测 | 待测 | 存在实体时仍完整返回 6 实体面 + 2 片体面及对应边 |
| **T22** | `move_copy_rot_deg_and_mirror_sheet_body` | **`v0.27.0` 移动/复制实体 `rot_deg` 四象限旋转复制 + 片体 `mirror_body`** | ✅ PASS (`8.7s`, `4 solids, 2 sheets`) | 待测 | 待测 | 校验 90°×3 真实分布（`x=[-19,19]mm`）且镜像面积一致 |
| **T23** | `hide_sketches_and_planes_and_clean_capture` | **`v0.27.0` `hide_sketches_and_planes=True` 幂等隐藏与无杂线清选截图** | ✅ PASS (`6.11s`, `2->0 sketches, 40KB`) | 待测 | 待测 | 首次隐藏 2 个草图、二次幂等为 0、`hide_all_types=False` 截图正常 |
| **T24** | `crosscad_directions` | **`v0.32.0`（PR #3）`ir_frame` 旋转轴选择与双向拉伸读回** | ✅ PASS (`7.67s`, `revolve_cx=0.03, extrude_cz=-0.01`) | 待测 | 待测 | 校验多构造线精确轴回读与 `depth2` / `through_all_both` 双向终止条件 |

- **SW2024 SP4 `v0.33.1` 原始 JSON 证据**：`docs/live-smoke-baseline-v0.33.1-sw2024.json`（**24/24 PASS**，2026-12-28）。
- **历史基线归档**：
  - `docs/live-smoke-baseline-v0.33.0-sw2024.json`（24/24 PASS，2026-12-28）
  - `docs/live-smoke-baseline-v0.32.0-sw2024.json`（24/24 PASS，2026-12-28）
  - `docs/live-smoke-baseline-v0.31.1-sw2024.json`（23/23 PASS，2026-12-28）
  - `docs/live-smoke-baseline-v0.31.0-sw2024.json`（23/23 PASS，2026-12-28）
  - `docs/live-smoke-baseline-v0.30.1-sw2024.json`（23/23 PASS，2026-12-28）
  - `docs/live-smoke-baseline-v0.30.0-sw2024.json`（23/23 PASS，2026-12-28）
  - `docs/live-smoke-baseline-v0.29.0-sw2024.json`（23/23 PASS，2m54s，2026-12-28）
  - `docs/live-smoke-baseline-v0.28.0-sw2024.json`（23/23 PASS，2026-12-27）
  - `docs/live-smoke-baseline-v0.27.2-sw2024.json`（23/23 PASS，5m39s，2026-12-27）
  - `docs/live-smoke-baseline-v0.27.1-sw2024.json`（23/23 PASS，3m30s，2026-12-27）
  - `docs/live-smoke-baseline-v0.27.0-sw2024.json`（23/23 PASS，3m14s，2026-12-27）
  - `docs/live-smoke-baseline-v0.26.5-sw2024.json`（19/19 PASS，2026-12-24）
  - `docs/live-smoke-baseline-v0.26.4-sw2024.json`（18/18 PASS，2026-12-24）
  - `docs/live-smoke-baseline-v0.23.0-sw2024.json`（16/16 PASS，1m39s，2026-12-24）
  - `docs/live-smoke-baseline-v0.19.0-sw2024.json`（12/12 PASS，1m24s，2026-12-24）
  - `docs/live-smoke-baseline-v0.17.5-sw2024.json`（12/12 PASS，1m05s，2026-12-23）
  - `docs/live-smoke-baseline-v0.8.8-sw2024.json`（12/12 PASS，2m24s，2026-12-17）
