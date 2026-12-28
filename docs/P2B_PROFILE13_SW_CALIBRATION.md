# CrossCAD-IR 二期 `P2-B` Profile 1.3 RFC 前置标定报告（SolidWorks 侧）

> 环境：`SolidWorks 2024 SP4（32.4.0）` · `MCP_Solidworks_Mechdog v0.33.1` · `crosscad-ir 1.2.1`  
> 日期：2026-12-28  
> 标定脚本：[`scripts/calibrate_p2b_profile13_sw.py`](../scripts/calibrate_p2b_profile13_sw.py)  
> 目的：为 `CrossCAD-IR` 二期 `P2-B` Profile 1.3 RFC 提供 SolidWorks 内核的**机器精度实测真值表**（`draft`、`rib` 与高频钣金/曲面 C1 节点），所有映射已在 [`compiler/solidworks/pycompiler/ir_schema.py`](../compiler/solidworks/pycompiler/ir_schema.py) 实现向后兼容的前置规范化，零破坏既有 `crosscad-ir/1.0–1.2` 行为。

---

## 一、Probe A：独立 `draft`（中性面拔模）实测真值表

- **基准实体**：`40 × 40 × 30 mm` 拉伸方柱（`V_box = 4.80000000e-5 m³`），拔模角 `5.0°`（`0.08726646 rad`），选中全部 4 个侧面。
- **解析棱台体积**：
  - 向内收缩（`V_in`）：`4.19763698e-5 m³`
  - 向外扩张（`V_out`）：`5.45747374e-5 m³`

| 中性面（规范法向 `n_neutral`） | SW `reverse` | 实测体积（`m³`） | 实测质心沿法向（`m`） | 几何结论 | 相对解析误差 |
| --- | --- | ---: | ---: | --- | ---: |
| `front`（`+Z`） | `false` | `4.19763698e-5` | `z = 0.01429891` | **沿 `+n_neutral` 向内收缩**（等效 `pull_direction = +n_neutral`） | `3.23e-16` |
| `front`（`+Z`） | `true` | `5.45747374e-5` | `z = 0.01561498` | **沿 `+n_neutral` 向外扩张**（等效 `pull_direction = -n_neutral`） | `1.24e-16` |
| `top`（`+Y`） | `false` | `4.19763698e-5` | `y = 0.01429891` | **沿 `+n_neutral` 向内收缩** | `1.61e-16` |
| `top`（`+Y`） | `true` | `5.45747374e-5` | `y = 0.01561498` | **沿 `+n_neutral` 向外扩张** | `1.24e-16` |
| `right`（`+X`） | `false` | `4.19763698e-5` | `x = 0.01429891` | **沿 `+n_neutral` 向内收缩** | `1.61e-16` |
| `right`（`+X`） | `true` | `5.45747374e-5` | `x = 0.01561498` | **沿 `+n_neutral` 向外扩张** | `1.24e-16` |

### Profile 1.3 `draft` 推荐契约（SW 标定结论）
- **单位与字段**：`neutral_plane`（`{"datum": "front"|"top"|"right"}` 或平面名）、`pull_direction`（世界空间单位向量 `[nx, ny, nz]`）、`angle`（弧度，严格满足 `0 < angle < pi/2`）、`faces`（非空几何面锚点数组，禁用拓扑下标）。
- **SW 确定性映射**（调用 `IFeatureManager.InsertMultiFaceDraft`）：
  - `angle_deg = math.degrees(angle)`
  - `reverse = (dot(pull_direction, n_neutral) < 0.0)`
- **已知边界**：开片体（`swSheetBody`）分型线拔模不适用中性面 `InsertMultiFaceDraft`（SW 执行层保持既有显式日志策略）。

```json
{
  "id": "draft_1",
  "type": "draft",
  "neutral_plane": { "datum": "front" },
  "pull_direction": [0.0, 0.0, 1.0],
  "angle": 0.08726646259971647,
  "faces": [
    { "kind": "plane", "near": [0.02, 0.0, 0.015], "dir": [1.0, 0.0, 0.0] }
  ]
}
```

---

## 二、Probe B：`rib`（加强筋）显式方向与厚度侧实测真值表

针对 `InsertRib(Is2Sided, ReverseThicknessDir, Thickness, ..., ReverseMaterialDir, ..., IsNormToSketch, ...)` 完成三组正交实测：

### B1：垂直草图筋（`is_norm_to_sketch=true`）厚度侧标定
模型：`60 × 40 × 25 mm` 开口 U 槽壳体（壁厚 `3 mm`，顶面 `z=0.025`），草图位于 `Front +0.018`（线段 `(-0.027, 0) → (+0.027, 0)`），筋厚 `4 mm`。

| 候选 `thickness_side` | SW 参数（`two_sided` / `reverse_thickness_dir`） | 实测体积（`m³`） | 实测质心 `CG_y`（`m`） | 几何结论 |
| --- | --- | ---: | ---: | --- |
| `"both"` | `true` / `false` | `2.83560000e-5` | `0.0` | **两侧对称加厚** |
| `"side1"` | `false` / `false` | `2.83560000e-5` | `+0.00022852` | **偏 `+sketch_ydir`（`+Y`）单侧加厚** |
| `"side2"` | `false` / `true` | `2.83560000e-5` | `-0.00022852` | **偏 `-sketch_ydir`（`-Y`）单侧加厚** |

### B2：闭合不对称空腔材料延伸方向标定（`is_norm_to_sketch=true`）
模型：`60 × 40 × 30 mm` 闭腔壳（底板顶 `z=0.005`，顶板底 `z=0.025`，空腔基体体积 `4.20000000e-5 m³`）；筋草图位于偏下 `z=0.012`（向下净高 `7 mm` → `+1.4e-6 m³`，向上净高 `13 mm` → `+2.6e-6 m³`）。

| 候选 `flip_material` | SW `reverse_material_dir` | 实测体积（`m³`） | 实测质心 `CG_z`（`m`） | 延伸方向 |
| --- | --- | ---: | ---: | --- |
| `false` | `false` | `4.34000000e-5` | `0.01479032` | **沿 `-sketch_normal`（`-Z`，向下填满 `7 mm`）** |
| `true` | `true` | `4.46000000e-5` | `0.01520404` | **沿 `+sketch_normal`（`+Z`，向上填满 `13 mm`）** |

### B3：平行草图斜筋（`is_norm_to_sketch=false`）
模型：L 型支架（基体 `1.68000000e-5 m³`），`Top` 面斜筋 `(-0.014, -0.030) → (0.014, -0.006)`，厚 `4 mm`，双侧对称。

| 候选 `direction` | SW `is_norm_to_sketch` | 实测 `V`（`m³`） | 增量 `dV`（`m³`） | 解析三角柱 `0.5×0.028×0.024×0.004` | 相对误差 |
| --- | --- | ---: | ---: | ---: | ---: |
| `"parallel_to_sketch"` | `false` | `1.81440000e-5` | `1.34400000e-6` | `1.34400000e-6` | **`6.30e-16`** |

### Profile 1.3 `rib` 推荐契约（SW 标定结论）
- **`direction`**：`"normal_to_sketch" | "parallel_to_sketch"`（取代厂商私有 `"mode": "from_side"`）
- **`thickness_side`**：`"both" | "side1" | "side2"`（向后兼容旧 `symmetric` 布尔值）
- **`flip_material`**：`bool`（`false` = `-sketch_normal`，`true` = `+sketch_normal`）

```json
{
  "id": "rib_1",
  "type": "rib",
  "sketch": "sk_rib",
  "thickness": 0.004,
  "direction": "normal_to_sketch",
  "thickness_side": "both",
  "flip_material": false
}
```

---

## 三、Probe C：高频钣金与曲面 C1 节点实机基线（`final_reload`）

| 特征组合 | 构建状态 | 关键实测指标（SI） | RFC 准入前置条件备注 |
| --- | --- | --- | --- |
| `sheet_metal` + `edge_flange`（`80×50×2 mm`, `R=2 mm`, `90°`, `L=25 mm`） | `COMPLETED` (3/3) | `V = 1.03712389e-5 m³` · `A = 0.01098609 m²` · `12 plane + 2 cylinder` · `bbox = [-0.04,-0.002,-0.025]..[0.04,0.025,0.025]` | 建议显式写出 `bend_radius`、`length_type` 与边锚点（禁用拓扑下标） |
| `sheet_metal` + `sketched_bend`（`80×40×2 mm`, `R=2 mm`, `90°`） | `COMPLETED` (4/4) | `V = 6.40000000e-6 m³` · `A = 0.00688000 m²` · `12 plane + 2 cylinder` · `bbox = [-0.04,-0.002,-0.02]..[0.001644,0.039644,0.02]` | **`fixed`** 须为折弯前固定侧片面上的 3D 点 `{ "near": [x,y,z] }` |
| `surface_extrude` + `surface_offset` + `trim_surface`（`keep` / `remove`） | `COMPLETED` (6/6) | `surface_bodies = 3`, `faces = 3`, `area = 0.0064 m²` | **标定提示**：`trim_surface` 强制要求非空 **`pick_points`**，且点必须精确落在目标片体（如偏置后的 `so1` 平面）上并与裁剪工具存在真实交线；未命中交线时须在跨端验证中比较被裁片体单独面积而非整图总面积 |

---

## 四、向后兼容性与单测守护

- 已在 `compiler/solidworks/pycompiler/ir_schema.py`（`normalize_crosscad_ir`）接入上述候选字段前置规范化：
  - `draft`：`neutral_plane` → `plane`、`angle`（rad）→ `angle_deg`、`pull_direction` → `reverse`（按本报告实测真值表）。
  - `rib`：`direction` → `is_norm_to_sketch`、`flip_material` → `reverse_material_dir`、`thickness_side` → `two_sided` + `reverse_thickness_dir`。
- 离线单测守护：`adapters/claude/tests/test_v0340_p2b_profile13_calibration.py`（门禁第 **59** 项）。
