# MCP_Solidworks_Mechdog 跨版本 12 项实机冒烟测试基线（`v0.19.0`）

本基线对应官方实机冒烟脚本 `scripts/live_smoke_suite.py`（共 `T1`–`T12` 12 项）与一键离线门禁脚本 `scripts/crosscad_offline_gate.py`（**17 项**含 R9 工作树零污染校验），用于在 **SolidWorks 2024 SP4 / 2025 SP5 / 2026 SP0** 实机上捕获离线单测无法覆盖的 COM/API 回归。

## 1. 标准执行命令

```powershell
# 1) 一键离线全量门禁（17 项：单测 + 编译器 + 三套契约 + Cross-CAD/自由曲面/视觉合规专项 + R9 工作树零污染）
.venv\Scripts\python.exe scripts\crosscad_offline_gate.py --json-out offline_gate_report.json

# 2) 确保 SolidWorks 已启动（或允许 ensure_ready 自动冷启动），运行 12 项真机冒烟
.venv\Scripts\python.exe scripts\live_smoke_suite.py --json-out docs\live-smoke-baseline-v0.19.0-sw2024.json

# 仅跑指定用例
.venv\Scripts\python.exe scripts\live_smoke_suite.py --only T5,T9,T10,T12
```

> 离线契约与单测基线（`v0.19.0`，2026-12-24 实测全绿）：
> - `scripts/crosscad_offline_gate.py`：**17 / 17 PASS**（含 `worktree_clean_after_tests`）
> - `adapters/claude/tests`：**398 / 398 PASS**
> - `compiler/solidworks/pycompiler/tests/test_compiler.py`：**68 / 68 PASS**
> - `adapters/claude/tests/test_schema_contract.py`：**83 工具 / 14 资源 + 2 模板 / `VERSION=0.19.0` / `find_doc_drift()` 自动枚举门禁全绿**
> - `compiler/solidworks/pycompiler/tests/test_ir_schema_contract.py`：**28 词表组 / 204 词元同步**
> - `cad-planner/drawing/tests/test_draw_contract.py`：**10 组 / 37 词元同步**

---

## 2. 跨版本 12 项冒烟矩阵

| 编号 | 用例名 | 核心覆盖能力 | SW2024 SP4 (`32.4.0`, **`v0.19.0`**) | SW2025 SP5 (`33.5.0`) | SW2026 SP0 (`34.0.0`) | 备注 / 跨版本差异 |
|---|---|---|---|---|---|---|
| **T1** | `split_body` | `surface_finish_feature(split_body)` 实体分割 | ✅ PASS (`5.18s`, 2 bodies) | 历史验证 PASS | ✅ PASS (`v0.18.3`) | 高精度 12 位体积/面积回读 |
| **T2** | `convert_to_sheet_metal` | `sheet_metal_feature(convert_to_sheet_metal)` 实体转钣金 | ✅ PASS (`5.96s`, 4 bends) | 历史验证 PASS | ✅ PASS (`v0.18.3`) | `v0.5.6` 起已开放 |
| **T3** | `miter_flange` | `sheet_metal_feature(miter_flange)` 斜接法兰 | ✅ PASS (`6.61s`) | 历史验证 PASS | ✅ PASS (`v0.18.3`) | — |
| **T4** | `closed_corner` | `sheet_metal_feature(closed_corner)` 闭合角 | ✅ PASS (`9.41s`) | 历史验证 PASS | ✅ PASS (`v0.18.3`) | — |
| **T5** | `arc_mid_and_hint` | 弧边真实中点 + 圆角失败诊断快照 | ✅ PASS (`4.42s`, `dist=0.0m`) | 待复测 | ✅ PASS (`v0.18.3`, `dist=0.0m`) | `v0.17.4` 新增 `curve_type=3004` 弦中点投影防护 |
| **T6** | `rectangle_cx_cy_revolve` | `rectangle(cx,cy)` 中心点 + 旋转体积精度 | ✅ PASS (`4.57s`, `err=0.0%`) | 历史验证 PASS | ✅ PASS (`v0.18.3`) | — |
| **T7** | `front_offset_auto_compensation` | 偏移基准面无 `frame` 草图轴翻转自动补偿 | ✅ PASS (`7.03s`, `err=0.0%`) | 待复测 | ✅ PASS (`v0.18.3`, `err=0.0%`) | — |
| **T8** | `chunked_analyze_and_discard` | 分页分析 + 失败丢弃文档（`discard_on_failure=True`） | ✅ PASS (`8.67s`, 11 faces) | 待复测 | ✅ PASS (`v0.18.3`) | — |
| **T9** | `assembly_gram_schmidt_and_pattern` | 装配体矩阵正交化 + 零部件阵列 | ✅ PASS (`10.74s`, 2 comps) | 待复测 | ✅ PASS (`v0.18.3`) | 较 `v0.8.8` (`42.01s`) 提速 **3.9×** |
| **T10** | `ir_face_loop_outer_fillet` | IR `edge_conditions(face, loop="outer")` + `propagate_tangent=False` | ✅ PASS (`6.98s`, 2 holes intact) | 待复测 | ✅ PASS (`v0.18.3`) | 较 `v0.8.8` (`18.52s`) 提速 **2.7×** |
| **T11** | `edges_length_zero_com` | `analyze_model(edges)` 直线/闭圆 `length` 零额外 COM + 热缓存 | ✅ PASS (`0.05s`, 16L+2C) | 待复测 | ✅ PASS (`v0.18.3`) | 热缓存 ~40× 提速 |
| **T12** | `feature_map_pagination` | `analyze_model(feature_map, offset/limit)` 分页与 `created_faces` 契约 | ✅ PASS (`0.93s`, 9 feats, 11 faces) | 待复测 | ✅ PASS (`v0.18.3`) | `v0.18.2–v0.18.4` 补齐首特征 M4 与 `created_faces[].area` 9 位精度 |

- **SW2024 SP4 `v0.19.0` 原始 JSON 证据**：`docs/live-smoke-baseline-v0.19.0-sw2024.json`（**12/12 PASS**，总耗时 **1m24s**，2026-12-24）。
- **历史基线归档**：
  - `docs/live-smoke-baseline-v0.17.5-sw2024.json`（12/12 PASS，1m05s，2026-12-23）
  - `docs/live-smoke-baseline-v0.8.8-sw2024.json`（12/12 PASS，2m24s，2026-12-17）

---

## 3. 关键性能与扩展能力实机基线（SW2024 SP4，`v0.19.0`）

| 场景 | 基线结果 (`v0.19.0`) | 说明 |
|---|---|---|
| `live_smoke_suite.py`（T1–T12 全套真机冒烟） | **12/12 PASS（`84 s`）** | 较 `v0.8.8`（`144 s`）提速 **1.7×** |
| `surface_revolve` + `thicken` → `save_analysis` 自动 IR | **PASS（`ir=unverified`, 3 节点）** | 自动映射 `['sketch', 'surface_revolve', 'thicken']`（Front/Top/Right/偏置面全通） |
| 有理 NURBS 样条（`weights=[1.0, 0.7071, 1.0, 1.0]`） | **PASS（`1/1` 节点）** | `ISplineParamData.Dimension=4` 齐次控制点 |
| 装配体 `set_component_appearance` + `capture_view(return_image=True)` | **PASS（`image/png`, `27,295 B`）** | 原生 MCP `ImageContent` + 偏好自动还原 |
| 4 段闭合跑道 `curve_pattern`（`merge_endpoints=True`） | **PASS（`3/3` 节点，`constraint_count=5`）** | 禁用 `AddToDB` + 自动端点重合约束 |
| `surface_cut` 完全贯穿场景 | **FAIL-CLOSED（`SURFACE_CUT_FAILED`）** | 零静默假成功 |
| `Sport_Glasses_v0161`（3 实体自由曲面 20 节点纯 IR 跨机包） | **`strict_topology_pass (18/18)`** | `dV=0.0151%`, `dA=0.0006%`, `3-40-88-52 EXACT` |
| `H-845_Actuator_Bracket` 全自动 27/27 IR 重建精度 | **`dV=-0.0003%`, `1-102-233-122 EXACT`** | **STRICT PASS** |
