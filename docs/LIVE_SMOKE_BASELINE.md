# MCP_Solidworks_Mechdog 跨版本 12 项实机冒烟测试基线（`v0.17.5`）

本基线对应官方实机冒烟脚本 `scripts/live_smoke_suite.py`（共 `T1`–`T12` 12 项）与一键离线门禁脚本 `scripts/crosscad_offline_gate.py`（11 项含 R9 工作树零污染校验），用于在 **SolidWorks 2024 SP4 / 2025 SP5 / 2026 SP0** 实机上捕获离线单测无法覆盖的 COM/API 回归。

## 1. 标准执行命令

```powershell
# 1) 一键离线全量门禁（11 项：单测 + 编译器 + 三套契约 + Cross-CAD 专项 + R9 工作树零污染）
.venv\Scripts\python.exe scripts\crosscad_offline_gate.py --json-out offline_gate_report.json

# 2) 确保 SolidWorks 已启动（或允许 ensure_ready 自动冷启动），运行 12 项真机冒烟
.venv\Scripts\python.exe scripts\live_smoke_suite.py --json-out docs\live-smoke-baseline-v0.17.5-sw2024.json

# 仅跑指定用例
.venv\Scripts\python.exe scripts\live_smoke_suite.py --only T5,T9,T10,T12
```

> 离线契约与单测基线（`v0.17.5`，2026-12-23 实测全绿）：
> - `scripts/crosscad_offline_gate.py`：**11 / 11 PASS**（含 `worktree_clean_after_tests`）
> - `adapters/claude/tests`：**377 / 377 PASS**
> - `compiler/solidworks/pycompiler/tests/test_compiler.py`：**68 / 68 PASS**
> - `adapters/claude/tests/test_schema_contract.py`：**80 工具 / 14 资源 + 2 模板 / `VERSION=0.17.5` / `find_doc_drift()` 自动枚举门禁全绿**
> - `compiler/solidworks/pycompiler/tests/test_ir_schema_contract.py`：**28 词表组 / 204 词元同步**
> - `cad-planner/drawing/tests/test_draw_contract.py`：**10 组 / 37 词元同步**

---

## 2. 跨版本 12 项冒烟矩阵

| 编号 | 用例名 | 核心覆盖能力 | SW2024 SP4 (`32.4.0`, **`v0.17.5`**) | SW2025 SP5 (`33.5.0`) | SW2026 SP0 (`34.0.0`) | 备注 / 跨版本差异 |
|---|---|---|---|---|---|---|
| **T1** | `split_body` | `surface_finish_feature(split_body)` 实体分割 | ✅ PASS (`4.60s`, 2 bodies) | 历史验证 PASS | ✅ PASS (`v0.16.2`) | 较 `v0.8.8` (`10.25s`) 提速 **2.2×** |
| **T2** | `convert_to_sheet_metal` | `sheet_metal_feature(convert_to_sheet_metal)` 实体转钣金 | ✅ PASS (`5.29s`, 4 bends) | 历史验证 PASS | ✅ PASS (`v0.16.2`) | `v0.5.6` 起已开放 |
| **T3** | `miter_flange` | `sheet_metal_feature(miter_flange)` 斜接法兰 | ✅ PASS (`5.05s`) | 历史验证 PASS | ✅ PASS (`v0.16.2`) | 较 `v0.8.8` (`10.68s`) 提速 **2.1×** |
| **T4** | `closed_corner` | `sheet_metal_feature(closed_corner)` 闭合角 | ✅ PASS (`7.71s`) | 历史验证 PASS | ✅ PASS (`v0.16.2`) | 较 `v0.8.8` (`13.80s`) 提速 **1.8×** |
| **T5** | `arc_mid_and_hint` | 弧边真实中点 + 圆角失败诊断快照 | ✅ PASS (`2.89s`, `dist=0.0m`) | 待复测 | ✅ PASS (`v0.16.2`, `dist=0.0m`) | `v0.17.4` 新增 `curve_type=3004` 弦中点投影防护 |
| **T6** | `rectangle_cx_cy_revolve` | `rectangle(cx,cy)` 中心点 + 旋转体积精度 | ✅ PASS (`4.14s`, `err=0.0%`) | 历史验证 PASS | ✅ PASS (`v0.16.2`) | — |
| **T7** | `front_offset_auto_compensation` | 偏移基准面无 `frame` 草图轴翻转自动补偿 | ✅ PASS (`5.57s`, `err=0.0%`) | 待复测 | ✅ PASS (`v0.16.2`, `err=0.0%`) | — |
| **T8** | `chunked_analyze_and_discard` | 分页分析 + 失败丢弃文档（`discard_on_failure=True`） | ✅ PASS (`5.28s`, 11 faces) | 待复测 | ✅ PASS (`v0.16.2`) | — |
| **T9** | `assembly_gram_schmidt_and_pattern` | 装配体矩阵正交化 + 零部件阵列 | ✅ PASS (`7.31s`, 2 comps) | 待复测 | ✅ PASS (`v0.16.2`) | 较 `v0.8.8` (`42.01s`) 提速 **5.7×** |
| **T10** | `ir_face_loop_outer_fillet` | IR `edge_conditions(face, loop="outer")` + `propagate_tangent=False` | ✅ PASS (`4.54s`, 2 holes intact) | 待复测 | ✅ PASS (`v0.16.2`) | 较 `v0.8.8` (`18.52s`) 提速 **4.1×** |
| **T11** | `edges_length_zero_com` | `analyze_model(edges)` 直线/闭圆 `length` 零额外 COM + 热缓存 | ✅ PASS (`0.03s`, 16L+2C) | 待复测 | ✅ PASS (`v0.16.2`) | 热缓存 ~62× 提速 |
| **T12** | `feature_map_pagination` | `analyze_model(feature_map, offset/limit)` 分页与 `created_faces` 契约 | ✅ PASS (`0.73s`, 9 feats, 11 faces) | 待复测 | ✅ PASS (`v0.16.2`) | `v0.17.4` 补齐 `delta_volume`/`delta_area` 与 `surface_kind` |

- **SW2024 SP4 `v0.17.5` 原始 JSON 证据**：`docs/live-smoke-baseline-v0.17.5-sw2024.json`（**12/12 PASS**，总耗时 **1m05s**，较 `v0.8.8` 2m24s 整体提速 **2.2×**，2026-12-23）。
- **历史基线归档**：`docs/live-smoke-baseline-v0.8.8-sw2024.json`（12/12 PASS，2m24s，2026-12-17）。

---

## 3. 关键性能与跨软件基线（SW2024 SP4）

| 场景 | 优化前 | 优化后 (`v0.17.5`) | 提升 / 结论 |
|---|---|---|---|
| `live_smoke_suite.py`（12 项全套真机冒烟） | `144 s`（`v0.8.8`） | **`65 s`**（`v0.17.5`） | **2.2× 提速**（12/12 PASS） |
| `ReadEdges`（200 边，热缓存） | `2,118 ms` | **`34 ms`** | **62×**（`v0.7.0`） |
| 40 段正多边形草图 + 拉伸（S7 批量合并） | `43+` HTTP 调用 | **`exec_calls=3`** | **14× 减少往返**（`v0.17.0`） |
| `Sport_Glasses_v0161`（3 实体自由曲面 20 节点纯 IR 跨机包） | — | **`strict_topology_pass (18/18)`** | `dV=0.0151%`, `dA=0.0006%`, `3-40-88-52 EXACT`（`v0.17.1`） |
| `H-845_Actuator_Bracket` 全自动 27/27 IR 重建精度 | `dV=-1.5573%`, 1-94-207-104 | **`dV=-0.0003%`, `1-102-233-122 EXACT`** | **STRICT PASS**（`v0.8.7`） |
