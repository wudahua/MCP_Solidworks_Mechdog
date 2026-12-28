# STEP 工业级 16 样本基准压测与 `evaluate_crosscad_rebuild.py` 实机验收报告（`v0.32.0` → `v0.33.0-dev`）

> 测试日期：2026-12-28  
> 测试环境：Windows 11 x64 · SolidWorks 2024 SP4（`32.4.0`）· `MCP_Solidworks_Mechdog v0.32.0` 二进制（EXE SHA-256 `9949fedc...8e3b`）+ `v0.33.0-dev` Python 逆向/评估修复 · `quiddity 0.7.3`（Rust native wheel）  
> 复跑脚本：[scripts/step_industrial_benchmark.py](../scripts/step_industrial_benchmark.py) · 原始 JSON：[step-reverse-benchmark-v0.33.0-sw2024.json](step-reverse-benchmark-v0.33.0-sw2024.json)  
> 新增单测：[adapters/claude/tests/test_v0330_step_industrial_fixes.py](../adapters/claude/tests/test_v0330_step_industrial_fixes.py)  
> 对比前代：[STEP_REVERSE_BENCHMARK_v0140.md](STEP_REVERSE_BENCHMARK_v0140.md) · [STEP_REVERSE_BENCHMARK_v0220.md](STEP_REVERSE_BENCHMARK_v0220.md)

---

## 1. 修复前后总览（16 样本实机压测）

| 指标 | 修复前（`v0.32.0`） | 修复后（`v0.33.0-dev`） | 变化 |
|---|---:|---:|---|
| 参数化基准件 **`s01`–`s12` `PASS_STRICT_EXTENDED`** | 7 / 12 (58.3%) | **12 / 12 (100%)** | **+5 件全绿** |
| **L5 原生完全定义 + Gate E/F 全 PASS** | 7 / 16 | **12 / 16** | **+5 件直达 L5** |
| `L3_OR_PARTIAL` | 0 | **0** | 全部清零 |
| 真实 123 实例装配骨架 `SKELETON_READY` | 1 (`real_01`) | **1 (`real_01`)** | 零 COM `3.45s` |
| `FAIL_OR_UNSUPPORTED`（真实复杂外部件） | 8 | **3** | 净消 **5 项**失败（`real_03`/`real_04` 均已诚实留存原生树） |
| 全量压测总耗时（0 崩溃 / 0 挂起 / 0 残留文档） | 596.45 s | **513.32 s** | 提速 **13.9%** |

---

## 2. 16 样本逐项前后对照表

| 样本 ID | 类别 | 修复前（`v0.32.0`） | 修复后（`v0.33.0-dev`） | 路由 | `quiddity` ms | Gate E / F | 几何核验 / `dV` | 耗时 | 说明 |
|---|---|---|---|---|---:|---|---|---:|---|
| `s01_stepped_block_holes` | 2 台阶凸台 + 轴/横孔 | L5 (`-0.0000%`) | **L5** | `quiddity_prismatic` | 77.1 | PASS / PASS | `PASS_STRICT_EXTENDED` (`-0.0000%`) | 26.15 s | 零回归 |
| `s02_rect_through_pocket` | 矩形通槽板 | L5 (`0.0000%`) | **L5** | `quiddity_prismatic` | 14.7 | PASS / PASS | `PASS_STRICT_EXTENDED` (`0.0000%`) | 17.78 s | 零回归 |
| `s03_rect_blind_pocket` | 矩形盲腔板 | L5 (`0.0000%`) | **L5** | `quiddity_prismatic` | 16.1 | PASS / PASS | `PASS_STRICT_EXTENDED` (`-0.0000%`) | 17.70 s | 零回归 |
| `s04_slot_and_holes` | 腰形通槽 + 双孔板 | L5 (`0.0000%`) | **L5** | `quiddity_prismatic` | 55.8 | PASS / PASS | `PASS_STRICT_EXTENDED` (`0.0000%`) | 14.95 s | 零回归 |
| `s05_turned_shaft_bore` | 3 台阶回转轴 + 通孔 | L5 (`0.0000%`) | **L5** | `quiddity_revolve` | 56.3 | PASS / PASS | `PASS_STRICT_EXTENDED` (`0.0000%`) | 12.02 s | 零回归 |
| `s06_filleted_chamfered_block` | 圆角 + 倒角 + 通孔块 | L5 (`0.0000%`) | **L5** | `quiddity_prismatic` | 24.3 | PASS / PASS | `PASS_STRICT_EXTENDED` (`0.0000%`) | 19.45 s | 零回归 |
| `s07_counterbore_plate` | 4×M8 沉头孔板 | L5 (`0.0000%`) | **L5** | `quiddity_prismatic` | 76.4 | PASS / PASS | `PASS_STRICT_EXTENDED` (`-0.0000%`) | 35.03 s | 零回归 |
| **`s08_bolt_circle_flange`** | Ø100 法兰 + 凸台 + 6×Ø8 孔圆 | `none` / UNSUPPORTED | **L5** | `quiddity_revolve` | 303.3 | PASS / PASS | **`PASS_STRICT_EXTENDED` (`-0.0000%`)** | 24.48 s | **修复 2 + Gate E 线性草图尺寸优选**：`s01`–`s12` **12/12 全 L5** |
| **`s09_countersink_bracket`** | 2×Ø10 锪孔（45° 锥角）支架 | FAIL (`dV=0.2457%`) | **L5** | `quiddity_prismatic` | 51.0 | PASS / PASS | **`PASS_STRICT_EXTENDED` (`0.0000%`)** | 25.81 s | **修复 4**：同轴圆锥面锪孔倒角自动合成，`0.2457% → 0.0000%` |
| **`s10_hex_pocket_block`** | 正六边形盲腔块 | FAIL (`dV=-0.0002%`, `dA=10.31%`) | **L5** | `quiddity_prismatic` | 28.8 | PASS / PASS | **`PASS_STRICT_EXTENDED` (`-0.0002%`)** | 16.74 s | **修复 1**：`prismatic_pockets` 改 `mid_plane` 中点切除 |
| **`s11_thin_wall_housing`** | 4mm 薄壁盒 + 4×Ø6 安装孔 | FAIL (`dV=94.9379%`) | **L5** | `quiddity_prismatic` | 163.8 | PASS / PASS | **`PASS_STRICT_EXTENDED` (`-0.0000%`)** | 33.33 s | **修复 1**：`94.94% → 0.0000%` 彻底根除实心假重建 |
| **`s12_multi_body_pin_and_bush`** | 双实体 STEP（销 + 衬套） | `none` / UNSUPPORTED | **L5** | `quiddity_revolve` | 64.0 | PASS / PASS | **`PASS_STRICT_EXTENDED` (`-0.0000%`)** | 17.79 s | **修复 3**：多体 `turned_bodies` 循环 + `merge_result=False` |
| **`real_01_assem001_skeleton`** | 工业脚轮底盘装配（123 实例） | `SKELETON_READY` (修正键名) | **`SKELETON_READY`** | `quiddity_zero_com_skeleton` | 3448.0 | N/A | **23 零件 / 123 实例** | 3.45 s | 零 `LoadFile4` 稳定输出 |
| `real_02_h845_bottom_platform` | 真实 H-845 底板（1042 面） | `none` / UNSUPPORTED | `none` / UNSUPPORTED | `none` | 8373.0 | — | UNVERIFIED | — | 需复杂 2D 外轮廓切片（`brep_25d` 联动） |
| `real_03_h845_actuator_bracket` | 真实 H-845 支架（130 面） | `quiddity_prismatic`（30/46 死于 `qf1`） | `FAIL_GEOMETRY`（**18 原生特征**, E/F PASS） | `quiddity_prismatic` | 1470.1 | PASS / PASS | `FAIL` (`dV=221.48%`) | 103.24 s | **包围盒守卫 + 修复 5**：稳定回到 `quiddity_prismatic`，`cosmetic_modifiers_skipped` 留存 18 原生特征并诚实报告 `dV` |
| `real_04_small_semicircle` | 真实 Small Semicircle（71 面） | `BUILD_FAILED`（0 特征丢弃） | `FAIL_GEOMETRY`（**6 原生特征**, E/F PASS） | `quiddity_prismatic` | 758.1 | PASS / PASS | `FAIL` (`dV=87.48%`) | 35.38 s | **修复 5**：`cosmetic_modifiers_skipped` 成功保留 6 原生特征并诚实报告 `dV=87.48%`（说明非修饰本体几何仍有缺口） |

---

## 3. 已落地的 6 项修复清单

1. **修复 1（`quiddity_adapter.py`）**：`prismatic_pockets` 将 `pp["at"]` 正确视为轴向**中点**，由 `blind` 改为 `mid_plane` 切除（直接打通 `s10`、`s11` 至 L5 `0.0000%`）。
2. **修复 2（`quiddity_adapter.py`）**：抽出 `_build_hole_cut_nodes` 共用助手，在 `_build_turned_revolve_nodes` 中按 `step.origin` 平移局部轴向坐标并显式写入草图 `frame`；在无 `turned_bodies` 但 `turned_steps` 同轴时自动合成“阶梯回转体 + 孔圆切除”（打通 `s08` 至 `PASS_STRICT_EXTENDED` `0.0000%`）。
3. **修复 3（`quiddity_adapter.py`）**：支持 `len(turned_bodies) > 1` 多体回转循环合成（首体默认合并，后续体 `merge_result=False`），并用 `_is_hole_covered_by_bores` 去重内孔（打通 `s12` 至 L5 `0.0000%`）。
4. **修复 4（`quiddity_adapter.py`）**：新增 `_detect_coaxial_countersinks`，当 `hole.csink` 为空时从 `fingerprints.faces` 识别同轴圆锥面并按 `bbox` 确定入孔端面与圆边锚点（打通 `s09` 从 `0.2457%` → L5 `0.0000%`）。
5. **修复 5（`pipeline.py`）**：`run_step_to_sldprt` 同时兼容返回 `"FAILED | ..."` 与抛异常两种失败形态；当修饰圆角/倒角 `REFERENCE_UNRESOLVED` 时自动剥离修饰重试核心特征，显式记录 `cosmetic_modifiers_skipped` 并照常跑完 `compare_parts` 与 Gate E/F（诚实暴露 `real_04` 真实 `dV`）。
6. **修复 6（`evaluate_crosscad_rebuild.py`）**：原生兼容 `CrossCAD-IR` 标准 `handoff/*/baseline.json` 字段（`center_of_mass_m` 与 `source_cad` 存在时的 `density=1000` 惯量口径自动缩放），无需预处理。

---

## 4. `evaluate_crosscad_rebuild.py` 实机复核（零预处理原生 `CrossCAD-IR` `baseline.json`）

直接对字节级未修改的 4 份 `D:\CrossCAD-IR\CrossCAD-IR\handoff\catia\*\baseline.json` 复跑实机验收（`hash_check_before/after = True`, **4/4 全部 `core_strict`**）：

| 模型 | 节点 | 耗时 | `V_rel` | `A_rel` | `CG` 误差 | `tight_bbox` 误差 | `PM_rel` | 主轴角 |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| `catia_plate_with_hole_fillet` | 5/5 | 5.12 s | `4.515e-10` | `2.851e-09` | `0.00002 mm` | `0.00000 mm` | `7.361e-07` | `0.0°` |
| `catia_bolt_circle_flange` | 4/4 | 4.36 s | `9.953e-10` | `4.266e-09` | `0.00000 mm` | `0.00000 mm` | `2.321e-06` | `0.0°` |
| `catia_stepped_flange_block` | 7/7 | 8.06 s | `3.081e-10` | `1.251e-09` | `0.00004 mm` | `0.00000 mm` | `2.983e-06` | `0.0°` |
| `catia_block_with_var_fillet` | 3/3 | 3.95 s | `3.586e-06` | `4.341e-07` | `0.00022 mm` | `0.00000 mm` | `9.804e-06` | `0.00102°` |

外加 **5/5 在线容错检查全 PASS**（首轮实测：`timeout_receipt_recovery`、`checkpoint_graph_mismatch_guard`、`checkpoint_document_mismatch_guard`、`server_restart_tree_reconciliation`、`cross_slice_build`）。

---

## 5. `v0.33.0` 收口完成项与下一阶段（`v0.34.0`）建议

- **已收口（本版合入）**：
  1. `turned_steps` 兜底已增加 `_extract_outer_bbox_mm(rec) is None` 守卫，`real_03_h845_actuator_bracket` 稳定回到 `quiddity_prismatic` 并保留 18 个原生特征（E/F PASS）。
  2. `verifier.audit_native_tree` 在多特征复合件中优先选择草图线性驱动尺寸而非 360° 旋转角，`s08_bolt_circle_flange` 通过 Gate E，实现 **`s01`–`s12` 12/12 全 L5**。
- **下一阶段（`v0.34.0`）重点**：复杂真实工业件（`real_02` 1042 面底板、`real_03`/`real_04` 大 `dV` 本体轮廓）联动 `brep_25d` 2D 切片兜底 + SW 2025/2026 三版本 24 项实机冒烟拉齐 + PS5 片体收敛专项。
