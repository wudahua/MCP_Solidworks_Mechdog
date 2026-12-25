# MCP_Solidworks_Mechdog 跨版本实机冒烟测试基线（`v0.26.5` 归档 + `T20` 扩充）

本基线对应官方实机冒烟脚本 `scripts/live_smoke_suite.py`（已扩充至 **`T1`–`T20` 共 20 项**，新增 **`T20` `crosscad_directions`** 覆盖 Cross-CAD `ir_frame` 法向补偿、多构造线偏置共线回转轴重选与 `depth2`/`through_all_both` 双向拉伸回读）与一键离线门禁脚本 `scripts/crosscad_offline_gate.py`（**47 项**含 R9 工作树零污染校验），用于在 **SolidWorks 2024 SP4 / 2025 SP5 / 2026 SP0** 实机上捕获离线单测无法覆盖的 COM/API 回归。

## 1. 标准执行命令

```powershell
# 1) 一键离线全量门禁（47 项：单测 + 编译器 + 三套契约 + 历代专项 + Creo IR 回归 + R9 工作树零污染）
.venv\Scripts\python.exe scripts\crosscad_offline_gate.py --json-out offline_gate_report.json

# 2) 确保 SolidWorks 已启动（或允许 ensure_ready 自动冷启动），运行 20 项真机冒烟
.venv\Scripts\python.exe scripts\live_smoke_suite.py --json-out docs\live-smoke-baseline-v0.26.12-sw2026.json

# 仅跑指定用例（例如新增 T20 Cross-CAD 方向与双向拉伸项）
.venv\Scripts\python.exe scripts\live_smoke_suite.py --only T20
```

> 离线契约与单测基线（当前分支 `fix/creo-ir-cut-revolve`，基于 `v0.26.12`）：
> - `scripts/crosscad_offline_gate.py`：**47 / 47 PASS**（含 `worktree_clean_after_tests`）
> - `adapters/claude/tests/test_schema_contract.py`：**85 工具 / 14 资源 + 2 模板 / `VERSION=0.26.12` / `find_doc_drift()` 自动枚举门禁全绿**
> - `compiler/solidworks/pycompiler/tests/test_ir_schema_contract.py`：**28 词表组 / 212 词元同步**
> - `cad-planner/drawing/tests/test_draw_contract.py`：**10 组 / 37 词元同步**

---

## 2. 跨版本 20 项冒烟矩阵

| 编号 | 用例名 | 核心覆盖能力 | SW2024 SP4 (`32.4.0`, **`v0.26.5`**) | SW2025 SP5 (`33.5.0`) | SW2026 SP0 (`34.0.0`) | 备注 / 跨版本差异 |
|---|---|---|---|---|---|---|
| **T1** | `split_body` | `surface_finish_feature(split_body)` 实体分割 | ✅ PASS (`13.03s`, 2 bodies) | 历史验证 PASS | ✅ PASS (`v0.18.3`) | 高精度 12 位体积/面积回读 |
| **T2** | `convert_to_sheet_metal` | `sheet_metal_feature(convert_to_sheet_metal)` 实体转钣金 | ✅ PASS (`11.98s`, 4 bends) | 历史验证 PASS | ✅ PASS (`v0.18.3`) | `v0.5.6` 起已开放 |
| **T3** | `miter_flange` | `sheet_metal_feature(miter_flange)` 斜接法兰 | ✅ PASS (`14.63s`) | 历史验证 PASS | ✅ PASS (`v0.18.3`) | — |
| **T4** | `closed_corner` | `sheet_metal_feature(closed_corner)` 闭合角 | ✅ PASS (`20.32s`) | 历史验证 PASS | ✅ PASS (`v0.18.3`) | — |
| **T5** | `arc_mid_and_hint` | 弧边真实中点 + 圆角失败诊断快照 | ✅ PASS (`9.31s`, `dist=0.0m`) | 待复测 | ✅ PASS (`v0.18.3`, `dist=0.0m`) | `v0.17.4` 含 `curve_type=3004` 弦中点投影防护 |
| **T6** | `rectangle_cx_cy_revolve` | `rectangle(cx,cy)` 中心点 + 旋转体积精度 | ✅ PASS (`9.18s`, `err=0.0%`) | 历史验证 PASS | ✅ PASS (`v0.18.3`) | — |
| **T7** | `front_offset_auto_compensation` | 偏移基准面无 `frame` 草图轴翻转自动补偿 | ✅ PASS (`12.82s`, `err=0.0%`) | 待复测 | ✅ PASS (`v0.18.3`, `err=0.0%`) | — |
| **T8** | `chunked_analyze_and_discard` | 分页分析 + 失败丢弃文档（`discard_on_failure=True`） | ✅ PASS (`14.47s`, 11 faces) | 待复测 | ✅ PASS (`v0.18.3`) | — |
| **T9** | `assembly_gram_schmidt_and_pattern` | 装配体矩阵正交化 + 零部件阵列 | ✅ PASS (`24.71s`, 2 comps) | 待复测 | ✅ PASS (`v0.18.3`) | — |
| **T10** | `ir_face_loop_outer_fillet` | IR `edge_conditions(face, loop="outer")` + `propagate_tangent=False` | ✅ PASS (`11.33s`, 2 holes intact) | 待复测 | ✅ PASS (`v0.18.3`) | — |
| **T11** | `edges_length_zero_com` | `analyze_model(edges)` 直线/闭圆 `length` 零额外 COM + 热缓存 | ✅ PASS (`0.19s`, 16L+2C) | 待复测 | ✅ PASS (`v0.18.3`) | 热缓存 ~40× 提速 |
| **T12** | `feature_map_pagination` | `analyze_model(feature_map, offset/limit)` 分页与 `created_faces` 契约 | ✅ PASS (`5.64s`, 9 feats, 11 faces) | 待复测 | ✅ PASS (`v0.18.3`) | 含首特征 M4 与 `created_faces[].area` 9 位精度 |
| **T13** | `target_bodies_multibody_cut` | **`v0.20.2` 多实体切除 Feature Scope（`Mark=8` + `UseAutoSelect=false`）** | ✅ PASS (`18.71s`, `[6.4e-6, 8e-6]`) | 待测 | 待测 | 切槽跨越双实体但仅切除目标实体 |
| **T14** | `kernel_coincidence_congruence` | **`v0.21.0` `IBody2.GetCoincidenceTransform2` 内核全等判据** | ✅ PASS (`20.26s`, `CONGRUENT 1/1`) | 待测 | 待测 | 拉伸圆柱 vs 旋转圆柱 `identity=true` |
| **T15** | `step_to_sldprt_l5_roundtrip` | **`v0.22.0` `step_to_sldprt` L5 全链路回环（Gate D/E/F）** | ✅ PASS (`36.11s`, `L5`, `dV=0.0000%`) | 待测 | 待测 | `PASS_STRICT_EXTENDED`, `native=4, imported=0` |
| **T16** | `batched_assembly_and_quad_view` | **`v0.23.0` 连续组件批下推（`exec_calls=1`）+ 四视图视觉自检** | ✅ PASS (`78.49s`, `1 call, 4 imgs`) | 待测 | 待测 | 4 件单次 `insert_components` + `views="quad"` |
| **T17** | `tilted_plane_conic_boundary_surface` | **`v0.26.1/v0.26.3` 倾斜基准面（`CreatePlaneFixed2` + `support_kind="ref_plane"`）+ NURBS 双向边界曲面** | ✅ PASS (`12.96s`, `ref_plane`, 1 sheet) | 待测 | 待测 | 覆盖二次曲线/样式样条与倾斜构造面逆向闭环 |
| **T18** | `circular_surface_sweep_and_extend_edge_anchor` | **`v0.26.2/v0.26.4` 3D 草图曲面拉伸拔模 + 边锚点 `surface_extend` + 圆形轮廓 `surface_sweep`** | ✅ PASS (`12.12s`, 4/4 nodes, 2 sheets) | 待测 | 待测 | 覆盖 `InsertSweepSurface3` 与精确边锚点延伸 |
| **T19** | `intersection_split_delete_face_and_chained_knit` | **`v0.26.5` 相交分割线（`Mark=32/16`）+ 非平面删面 + `GetFeatures()` 链式缝合 + `delete_body` 清理** | ✅ PASS (`18.85s`, 13/13 nodes, 1 sheet/3 faces) | 待测 | 待测 | 覆盖 `InsertSplitLineIntersect(1)` 与原地更名体历史追踪 |
| **T20** | `crosscad_directions` | **Cross-CAD `ir_frame` 法向补偿 + 多构造线偏置共线回转轴重选 + `depth2`/`through_all_both` 双向拉伸回读** | 待测 | 待测 | 已在 `fix/creo-ir-cut-revolve` 实机验证 | 独立临时零件回归，覆盖静默方向翻转与轴选择集校验 |

- **SW2024 SP4 `v0.26.5` 原始 JSON 证据**：`docs/live-smoke-baseline-v0.26.5-sw2024.json`（**19/19 PASS**，2026-12-24）。
- **历史基线归档**：
  - `docs/live-smoke-baseline-v0.26.4-sw2024.json`（18/18 PASS，2026-12-24）
  - `docs/live-smoke-baseline-v0.23.0-sw2024.json`（16/16 PASS，1m39s，2026-12-24）
  - `docs/live-smoke-baseline-v0.19.0-sw2024.json`（12/12 PASS，1m24s，2026-12-24）
  - `docs/live-smoke-baseline-v0.17.5-sw2024.json`（12/12 PASS，1m05s，2026-12-23）
  - `docs/live-smoke-baseline-v0.8.8-sw2024.json`（12/12 PASS，2m24s，2026-12-17）
