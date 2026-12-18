# MCP_Solidworks_Mechdog 跨版本 12 项实机冒烟测试基线（`v0.8.8`）

本基线对应官方实机冒烟脚本 `scripts/live_smoke_suite.py`（共 `T1`–`T12` 12 项），用于在 **SolidWorks 2024 SP4 / 2025 SP5 / 2026 SP0** 实机上捕获离线单测无法覆盖的 COM/API 回归。

## 1. 标准执行命令

```powershell
# 确保 SolidWorks 已启动（或允许 ensure_ready 自动冷启动）
.venv\Scripts\python.exe scripts\live_smoke_suite.py --json-out live_smoke_report.json

# 仅跑指定用例
.venv\Scripts\python.exe scripts\live_smoke_suite.py --only T5,T9,T10,T12
```

> 离线契约门禁（发布前必跑）：
> - `adapters/claude/tests/test_schema_contract.py`（工具/资源/模板/VERSION/`find_doc_drift()`）
> - `compiler/solidworks/pycompiler/tests/test_ir_schema_contract.py`（IR 词汇集同步）
> - `compiler/solidworks/pycompiler/tests/test_compiler.py`（68 项；`pytest compiler/solidworks/pycompiler/tests` 含 `test_ir_schema_contract.py` 共 69 项）
> - `python -m unittest discover -s adapters/claude/tests`（223/223）

---

## 2. 跨版本 12 项冒烟矩阵

| 编号 | 用例名 | 核心覆盖能力 | SW2024 SP4 (`32.4.0`, `v0.8.8`) | SW2025 SP5 (`33.5.0`) | SW2026 SP0 (`34.0.0`) | 备注 / 跨版本差异 |
|---|---|---|---|---|---|---|
| **T1** | `split_body` | `surface_finish_feature(split_body)` 实体分割 | ✅ PASS (`10.25s`, 2 bodies) | 历史验证 PASS | ✅ PASS (`v0.8.8`) | `v0.5.6` 起已开放 |
| **T2** | `convert_to_sheet_metal` | `sheet_metal_feature(convert_to_sheet_metal)` 实体转钣金 | ✅ PASS (`7.84s`, 4 bends) | 历史验证 PASS | ✅ PASS (`v0.8.8`) | `v0.5.6` 起已开放 |
| **T3** | `miter_flange` | `sheet_metal_feature(miter_flange)` 斜接法兰 | ✅ PASS (`10.68s`) | 历史验证 PASS | ✅ PASS (`v0.8.8`) | `v0.5.6` 起已开放 |
| **T4** | `closed_corner` | `sheet_metal_feature(closed_corner)` 闭合角 | ✅ PASS (`13.80s`) | 历史验证 PASS | ✅ PASS (`v0.8.8`) | `v0.5.6` 起已开放 |
| **T5** | `arc_mid_and_hint` | 弧边真实中点 + 圆角失败诊断快照（`mid`/`min_adjacent_face_width_est`） | ✅ PASS (`8.48s`, `dist=0.0m`) | 待复测 | ✅ PASS (`v0.8.8`, `dist=0.0m`) | `v0.8.1` 预快照 `preDiagDescs` 修复 SW2026 代理失效 |
| **T6** | `rectangle_cx_cy_revolve` | `rectangle(cx,cy)` 中心点 + 旋转体积精度 | ✅ PASS (`6.43s`, `err=0.0%`) | 历史验证 PASS | ✅ PASS (`v0.8.8`) | `v0.5.6` 修复中心字段 |
| **T7** | `front_offset_auto_compensation` | 偏移基准面无 `frame` 草图轴翻转自动补偿 | ✅ PASS (`9.01s`, `err=0.0%`) | 待复测 | ✅ PASS (`v0.8.8`, `err=0.0%`) | `v0.8.5` 起 `FLIPPED_FACE_NORMAL` 仅对 `auto_generated` 图生效 |
| **T8** | `chunked_analyze_and_discard` | 分页分析 + 失败丢弃文档（`discard_on_failure=True`） | ✅ PASS (`7.10s`, 11 faces) | 待复测 | ✅ PASS (`v0.8.8`) | — |
| **T9** | `assembly_gram_schmidt_and_pattern` | 装配体矩阵正交化 + 零部件阵列 | ✅ PASS (`42.01s`, 2 comps) | 待复测 | ✅ PASS (`v0.8.8`) | `v0.8.4` 新增 `datum_plane`/`@assembly`/嵌套路径 |
| **T10** | `ir_face_loop_outer_fillet` | IR `edge_conditions(face, loop="outer")` + `propagate_tangent=False` | ✅ PASS (`18.52s`, 2 holes intact) | 待复测 | ✅ PASS (`v0.8.8`) | `v0.8.7` 对齐 `KeepFeatures=true` |
| **T11** | `edges_length_zero_com` | `analyze_model(edges)` 直线/闭圆 `length` 零额外 COM + 热缓存 | ✅ PASS (`0.06s`, 16L+2C) | 待复测 | ✅ PASS (`v0.8.8`) | 热缓存 ~62× 提速 |
| **T12** | `feature_map_pagination` | `analyze_model(feature_map, offset/limit)` 分页与 `created_faces` 契约 | ✅ PASS (`2.34s`, 9 feats) | 待复测 | ✅ PASS (`v0.8.8`, 9 feats) | `v0.8.9` 新增 `90s` 软预算保护与 `created_faces.area` 校验 |

- **SW2024 SP4 `v0.8.8` 原始 JSON 证据**：`docs/live-smoke-baseline-v0.8.8-sw2024.json`（**12/12 PASS**，总耗时 **2m24s**，2026-12-17）。

---

## 3. 关键性能基线（SW2024 SP4）

| 场景 | 优化前 | 优化后 (`v0.8.8`) | 提升 |
|---|---|---|---|
| `ReadEdges`（200 边，热缓存） | `2,118 ms` | `34 ms` | **62×**（`v0.7.0`） |
| `H-845_Actuator_Bracket`（102 面 / 36 特征）`feature_map(offset=0, limit=25)` | `168.9 s`（超时 >120s） | **`78.8 s`**（`COMPLETED`） | **2.14×**（`v0.8.8`） |
| `H-845_Actuator_Bracket` 全自动 27/27 IR 重建精度 | `dV=-1.5573%`, 1-94-207-104 | **`dV=-0.0003%`, `1-102-233-122 EXACT`** | **STRICT PASS**（`v0.8.7`） |
