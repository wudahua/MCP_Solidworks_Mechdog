# File Provenance & MIT Clean-Room Boundary (`PROVENANCE.md`)

> 对应 `CrossCAD-IR` 实施方案任务 **`SW-07`**（统计来源：`git log --follow --format='%an' -- <file>`，截至 `v0.31.0`）。

本仓库分叉自上游开源项目 **`eyfel/mcp-server-solidworks`**（SolidPilot，基线提交 `17656272`，协议 **AGPL-3.0**）。为严格守住 [`wudahua/CrossCAD-IR`](https://github.com/wudahua/CrossCAD-IR)（**MIT**）的 Clean-Room 隔离红线，所有跨 CAD 相关文件按真实 Git 作者历史分为两类：

## 1. 纯原创（仅 `wudahua` 作者）— 可按 MIT Clean-Room 语义参考或独立抽离

以下文件在 `git log --follow` 中**全部历史作者均为 `wudahua`**，不包含上游 SolidPilot 源码：

| 文件路径 | `git log --follow` 作者 | 用途 | MIT 抽离资格 |
| --- | --- | --- | --- |
| `adapters/claude/crosscad_adapter.py` | `wudahua` | CrossCAD-IR L1 离线合规子进程适配器 | ✅ 可独立评估抽离 |
| `adapters/claude/crosscad_export.py` | `wudahua` | Layer 0 → Layer 1 导出收紧器（`SW-04`） | ✅ 可独立评估抽离 |
| `adapters/claude/crosscad_package.py` | `wudahua` | `crosscad-package/1` 打包导出/校验辅助 | ✅ 可独立评估抽离 |
| `scripts/crosscad_evidence.py` | `wudahua` | `crosscad-evidence/1` L3 `final_reload` 证据生成器 | ✅ 可独立评估抽离 |
| `scripts/crosscad_offline_gate.py` | `wudahua` | 46 项离线门禁与工作树零污染校验器 | ✅ 可独立评估抽离 |

> **说明**：向 `CrossCAD-IR` 归档 `handoff/solidworks/` 的文件（`manifest.json` / `model.ir.json` / `baseline.json`）仅为纯声明式 JSON 数据与 SI 物理基准，不含任何可执行代码。

## 2. 上游派生 / 多人混合 — 严格保持 AGPL-3.0，禁止抽入 MIT 仓库

以下文件包含上游 SolidPilot（`eyfel`）或其他协作者提交，**一律严禁**抽入 `CrossCAD-IR` 或以 MIT 重新许可：

| 文件路径 | `git log --follow` 作者 | 说明 | 许可证 |
| --- | --- | --- | --- |
| `adapters/claude/server.py` | `eyfel, wudahua, xiechangbin` | MCP 工具入口与服务编排层 | **AGPL-3.0**（禁抽） |
| `compiler/solidworks/pycompiler/ir_schema.py` | `eyfel, wudahua, xiechangbin` | SolidWorks Layer 0/1 IR 校验器 | **AGPL-3.0**（禁抽） |
| `compiler/solidworks/pycompiler/compiler.py` | `eyfel, wudahua, xiechangbin` | SolidWorks 确定性执行编译器 | **AGPL-3.0**（禁抽） |
| `compiler/solidworks/pycompiler/lowering.py` | `eyfel, wudahua, xiechangbin` | SolidWorks 工具调用 lowering 层 | **AGPL-3.0**（禁抽） |
| `compiler/solidworks/pycompiler/resolver.py` | `eyfel, wudahua` | SolidWorks 几何锚点解析器 | **AGPL-3.0**（禁抽） |
| `execution/solidworks/**` | `eyfel, wudahua, xiechangbin` | .NET 4.8 COM 执行服务 | **AGPL-3.0**（禁抽） |

## 3. 核查命令

任何维护者或 PR 评审人可随时执行以下命令复核单文件作者历史：

```powershell
git log --follow --format="%an" -- <file_path> | Sort-Object -Unique
```
