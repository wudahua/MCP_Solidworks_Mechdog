# MCP_Solidworks_Mechdog 生产运维手册

> 适用版本：`v0.33.0+`（面向 `v1.0.0` LTS 收口）  
> 目标环境：Windows 10/11 x64 + SolidWorks 2024 / 2025 / 2026 + .NET Framework 4.8 + Python 3.9+

---

## 1. 环境前提与快速安装

| 组件 | 要求 | 说明 |
| --- | --- | --- |
| 操作系统 | Windows 10/11 x64 | COM Automation 仅支持 Windows |
| SolidWorks | 2024 SP4 / 2025 SP5 / 2026 SP0 | 需本机已激活有效许可；启动时动态解析 Interop |
| .NET 运行时 | .NET Framework 4.8 | Win10/11 默认自带；预编译 ZIP 无需 VS2022 |
| Python | 3.9+ x64（推荐 3.11+ 独立 `.venv`） | 依赖见 `adapters/claude/requirements.txt` |
| 执行层目录 | `execution\solidworks\SolidworksExecution\bin\Release\` | 严格 **10 文件运行时白名单**，禁止混入 `SolidWorks.Interop.*.dll` |

### 标准安装步骤（免编译）

```powershell
git clone https://github.com/wudahua/MCP_Solidworks_Mechdog.git
cd MCP_Solidworks_Mechdog
python -m venv .venv
& .\.venv\Scripts\python.exe -m pip install -r .\adapters\claude\requirements.txt
# 从 GitHub Releases 下载对应版本 ZIP，解压根目录 10 个运行时文件至 bin\Release\
# 执行只读 8 项体检与客户端一键注册
& .\.venv\Scripts\python.exe .\scripts\cad_doctor.py
.\scripts\register_mcp.ps1 -RunDoctor
```

> 默认注册 `MECHDOG_MCP_DISCOVERY=search`（置顶 5 工具，节省约 95% 上下文 Token）；需全量 85 工具可传入 `-Discovery full`。

---

## 2. 一键安全升级与双 SHA-256 校验

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\upgrade_mechdog.ps1
```

升级脚本自动执行以下 fail-closed 流程：
1. 优雅停止旧版 `MCP_Solidworks_Mechdog.exe`（不强制关闭用户的 SolidWorks 文档）；
2. 拉取最新仓库代码；
3. 从 GitHub Releases 下载最新 `MCP_Solidworks_Mechdog-vX.Y.Z-win-x64.zip` 与 `SHA256SUMS.txt`；
4. **双哈希强校验**：同时核验 Release **ZIP 包**与解压后的 **`MCP_Solidworks_Mechdog.exe`** 的 SHA-256（任意不匹配立即终止）；
5. 清理目录中可能残留的旧版 `SolidWorks.Interop.*.dll` 与临时调试产物；
6. 运行 `scripts/cad_doctor.py` 完成升级后体检。

手动核验示例：

```powershell
Get-FileHash .\MCP_Solidworks_Mechdog-vX.Y.Z-win-x64.zip -Algorithm SHA256
Get-FileHash .\execution\solidworks\SolidworksExecution\bin\Release\MCP_Solidworks_Mechdog.exe -Algorithm SHA256
Get-Content .\SHA256SUMS.txt
```

---

## 3. 常见故障排障矩阵

| 现象 / 报错 | 根因 | 处理方案 |
| --- | --- | --- |
| `comAttached: false` 或无法挂接已运行的 SW | **UAC 权限不一致**（AI 客户端普通权限 vs SolidWorks 管理员权限，或反之） | 关闭一侧后以**相同权限级别**重启 AI 客户端与 SolidWorks（推荐双方均为普通用户权限） |
| 启动执行层提示端口 `5001` 被占用 | 残留旧版 `MCP_Solidworks_Mechdog.exe` 或其他服务占用 | `Get-NetTCPConnection -LocalPort 5001` 定位 PID 后停止旧执行层（与上游 SolidPilot 默认 `5000` 端口隔离） |
| `/health` 显示 `solidworksProcessCount > 1` 或 `solidworksWindowless > 0` | 异常退出遗留的**僵尸 `SLDWORKS.exe`** 无窗口进程，可能抢占 ROT/COM 句柄 | 先保存所有正常窗口中的文档，再清理无主窗口的 `SLDWORKS.exe`：`Get-Process SLDWORKS \| Where-Object { $_.MainWindowHandle -eq 0 } \| Stop-Process -Force` |
| `FileLoadException` / Interop 版本冲突 | `bin\Release\` 中残留某特定 SW 版本的 **`SolidWorks.Interop.*.dll`** | 删除 `bin\Release\` 下所有 `SolidWorks.Interop.*.dll`，由 `SolidWorksInteropResolver` 在运行时按本机安装路径动态加载 |
| `step_to_sldprt` 或 `compare_parts` 报告路径/身份不匹配 | **Windows 8.3 短路径**（如 `C:\Users\ADMINI~1\...`） | 升级至 `v0.27.2+`（已在 `open`/`save`/比较链路完成长路径归一化）；排查时尽量使用无特殊字符的绝对长路径 |
| `FEATUREWORKS_3D_INTERCONNECT_LINKED` | 导入的 STEP 文件仍处于 **3D Interconnect** 虚拟链接状态，直接调 FeatureWorks 会导致 COM 挂起 | 主动断开 3D Interconnect 链接，或使用 `step_to_sldprt` / `analyze_model(decompose_25d)` 路径（`v0.12.0+` 已内建临时开关 `try/finally` 自动还原） |
| `swVersion: "unknown"` 或 `/health` 返回 `busy: true` 长时间不恢复 | SW 弹出模态对话框（如重建错误、只读提示）阻塞单 STA 线程 | 切到 SolidWorks 前台关闭弹窗；执行层 `/health` 走独立原子快照不会阻塞，可用 `get_operation_status` 查询回执 |
| 跨机打开装配体找不到子件 | 绝对路径依赖 | 使用 `crosscad-package/1` 相对路径包或 `.mechdog/` 自包含导出包传递 |

---

## 4. 跨机最小交接包、`.mechdog/` 规范与断点恢复

### 4.1 `.mechdog/` 工件目录规范（`v0.31.1+`）

所有分析工件与运行时中间文件默认统一落盘至项目/模型同级 **`.mechdog/`** 目录（历史 `.solidpilot/` 仍保留只读回退兼容）：

- `.mechdog/<part>.analysis.json`：`save_analysis` 生成的持久化分析工件（含 `ir.graph`、特征树、`region_anchors` 与基准质量属性）；
- `.mechdog/*.checkpoint.json`：`checkpoint v2` 节点级断点文件，记录每个 IR 节点的执行状态、回执 ID 与生成的特征/组件名；
- `.mechdog/evidence/`：参考引用证据与重建对比报告。

### 4.2 跨机最小交接包（`crosscad-package/1`）

跨机器或跨 CAD（SolidWorks / Creo / CATIA）传递模型时，最小包仅需包含纯 JSON（零商业 `.SLDPRT`/`.SLDASM` 依赖）：

```text
<package>/
  manifest.json              # package_schema="crosscad-package/1", entry/root, parts[], baseline_file
  model.ir.json              # 零件 IR（或 assemblies/<name>.ir.json）
  parts/*.ir.json            # 装配引用的子零件 IR（相对路径）
  baseline.json              # source_cad 基准质量属性（volume_m3/surface_area_m2/center_of_mass_m/tight_bbox_m）
```

接收端直接调用 `submit_feature_graph(graph_file=".../manifest.json")` 或运行：

```powershell
& .\.venv\Scripts\python.exe .\scripts\evaluate_crosscad_rebuild.py --package <package_dir>
```

### 4.3 `checkpoint v2` 与 512 槽回执恢复

- 执行层内置 **512 槽 `RUNNING`-safe 操作回执池**，支持请求超时或 `409 Conflict` 后的幂等查询（`get_operation_status(operation_id)`）。
- 长图构建（如百特征曲面或大装配）启用 `checkpoint_path` 与 `resume=True` 后，中断重启可跳过已 `COMPLETED` 节点精确续跑，避免重复建模与状态漂移。

---

## 5. 离线门禁与实机冒烟验证流程

```powershell
# 1. 全量离线门禁（57/57 PASS，含全量单测、三套契约、AST 未定义全局名扫描与工作树零污染）
& .\.venv\Scripts\python.exe .\scripts\crosscad_offline_gate.py

# 2. 单独验证 Schema 与工具契约（85 工具 / 14 资源 / 2 模板 / VERSION 同步）
& .\.venv\Scripts\python.exe .\adapters\claude\tests\test_schema_contract.py -v

# 3. SolidWorks 实机冒烟回归（24 项 T1–T24；需本机 SW 已就绪且无未保存关键文档）
& .\.venv\Scripts\python.exe .\scripts\live_smoke_suite.py
```

- 实机基线记录：[docs/LIVE_SMOKE_BASELINE.md](LIVE_SMOKE_BASELINE.md)
- STEP 工业基准报告：[docs/STEP_REVERSE_BENCHMARK_v0330.md](STEP_REVERSE_BENCHMARK_v0330.md)
- 契约冻结清单：[docs/CONTRACT_FREEZE_v1.0.md](CONTRACT_FREEZE_v1.0.md)
