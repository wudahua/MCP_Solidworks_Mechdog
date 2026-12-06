# MCP_Solidworks_Mechdog

面向真实 SolidWorks 逆向与三维建模任务的维护型 MCP 分叉。

本仓库分叉自 [eyfel/mcp-server-solidworks](https://github.com/eyfel/mcp-server-solidworks)（SolidPilot），上游基线为 `17656272ece24d33396e98114caedcce615d5011`。上游开源版已归档；本分叉用于持续修复真实项目中发现的执行可信度、装配、读取器和 Feature Graph IR 问题。

## 统一标识

- GitHub 项目：`wudahua/MCP_Solidworks_Mechdog`
- MCP 内部名称：`MCP_Solidworks_Mechdog`
- WorkBuddy MCP 注册名称：`MCP_Solidworks_Mechdog`
- 默认执行服务地址：`http://localhost:5001`

端口 5001 用于与默认占用 5000 的上游 SolidPilot 执行服务隔离。两个服务不应同时驱动同一个 SolidWorks 文档。

## 核心能力

- 零件草图、拉伸、旋转、扫描、放样、筋、圆角、倒角、阵列、镜像和钣金。
- 装配组件、变换、配合、结构读取与比较。
- 工程图创建、视图、标注和 STEP/IGES/STL/PDF/DWG/DXF 导出。
- `save_analysis → Feature Graph IR → rebuild_from_ir → compare_parts` 逆向回环。
- DXF/DWG 图纸分析及 `submit_feature_graph` 正向建模。

## 当前分叉修复

- `compare_parts` / `compare_assemblies`：拒绝同名歧义和同文档比较，移除路径打开失败后的基名回退；读回实际活动文档并输出标题、保存路径和 hash 前缀。
- `verify_state`：增加 `activeDocumentPath`，并正确报告 PART / ASSEMBLY / DRAWING 类型。
- 装配组件读取：支持 `ReferencePattern` 阵列实例，使用 `GetComponents(true)` 做树序优先、全量兜底对账；通过 `GetSuppression2()` 明确区分 suppressed、lightweight 和 resolved，避免把轻化组件误报为抑制。
- 错误诊断：增加可选 tool/stage/HRESULT/selected_count/required_count，adapter 不再丢弃这些字段。
- `add_edge_feature`：索引边通过目标 `IEntity.Select4` 和显式 `SelectData.Mark=1` 选择，核验选择集数量，并区分选择失败与几何创建失败。
- 新增 `insert_components`、`set_component_transform`、`set_component_fixed`：支持 AddComponents3 批插入、13→16 变换显式转换及状态读回。
- 适配器默认 HTTP 超时为 120 秒（仍可用 `HTTP_TIMEOUT` 覆盖），避免慢速组件读取产生客户端假超时。
- 保存与导出响应返回执行守卫实际递增后的状态版本，避免下一次调用发生可避免的自动重同步。
- PathMate 读取为 `type="path"`；创建尚未开放。装配质量属性继续使用已验证代码路径 `analyze_model(mass_properties)`。
- `up_to_body`：IR 0.8.0-mechdog-draft 支持 `body_index`，C# boss 路径选择 SOLIDBODY、mark=1、UseFeatScope=false；cut 明确保留为缺口。
- `analyze_model(precision=6..12)`：默认 6 位兼容，严格重建可用 9 位；平面新增原始法向/点计算的常数项 `d`。
- `revolve.operation=boss|cut` 已接通 FeatureRevolve2.IsCut；thin revolve／thin extrude 支持 boss/cut、四种厚度方向及 IR 确定性下推，并通过 SolidWorks 2024 SP4 实机几何回归。R09 通过 7 个隔离零件验证规范化薄壁参数读回及 IR 校验／下推；普通旋转也输出 operation、angle、revolve_type 和反向标记。钣金薄壁切除仍明确拒绝。
- `save_analysis` 对含薄壁特征或普通单向旋转的零件自动生成完整 `unverified` IR：读取实际消费草图的全几何／frame，旋转使用唯一构造直线轴，并支持普通 blind／through_all／mid_plane 拉伸作为前置。R10 的 7 个薄壁零件和 R11 的 4 个普通旋转零件均完成全新文档重建及拓扑、体积、面积、质心一致比较。未知特征、非规范支撑、双向／中面／反向旋转或缺失引用会 fail closed（`graph=null`）；普通纯拉伸零件仍保留 `ir=null`，该切片不是通用全特征自动逆向器。
- 环阵列支持 `features` 多种子与真实生效的 `geometry_pattern`，编译器解析全部运行时种子名。
- 新增 `validate_ir`、`attach_ir`：确定性校验、源 hash 与文档类型核验、备份和原子写入，附着后只能为 unverified。
- 新增 `shell_feature` 与 IR `shell`：支持厚度、内外方向和移除面索引，mark=1 选面并验证特征树与几何读回。

上述修改已通过全量离线测试。`v0.1.1` 的 Release 候选在 SolidWorks 2024 SP4 上通过 R00–R09 全量复跑，以及 R10 薄壁、R11 普通旋转自动 IR 闭环；11 份实机报告均为 PASS，最终发布以同一源码提交和 EXE 哈希的证据闸门为准。

2026-12-06，`v0.1.0` 已在 SolidWorks 2024 SP4 上通过新零件、文档比较、索引边圆角、装配批量写入、up_to_body、圆形几何阵列、抽壳和 15 实例输送机只读实机回归。

输送机隔离副本完成 15/15 组件对账，读回 11 个 `ReferencePattern`、14 个 lightweight 和 1 个真正 suppressed；分析响应正确区分 PART／ASSEMBLY。排除真正抑制的未来版本 `Part 1-1` 后，其余 14 个实例的独立期望体积为 `0.0003536155 m³`，装配读回 `0.000353616 m³`，对账通过。完整特征树读取存在约 120 秒的性能边界；PathMate 创建、component_pattern 和 curve_pattern 等缺口仍未开放。thin revolve／thin extrude 属于 `v0.1.0` 的发布缺口，后续开发分支的验证不改写该 Release 的既有范围。

## 架构

```text
WorkBuddy / MCP Host
  → Python MCP Adapter
  → Feature Graph IR + deterministic pycompiler
  → C# .NET 4.8 REST execution service
  → single STA thread → SolidWorks COM
```

只有 C# 执行层接触 SolidWorks COM。编译器是确定性代码，不包含第二次 LLM 推理。

## 环境要求

- Windows 与可用的 SolidWorks 安装。
- .NET Framework 4.8、Visual Studio 2022/MSBuild。
- NuGet CLI：执行层使用旧式 `packages.config`，干净环境需先还原依赖；仅运行 MSBuild `-restore` 不会还原这些包。
- Python 3.9+；推荐为分叉建立独立虚拟环境。
- 支持 MCP stdio 的客户端。

## 安装与构建

在仓库根目录执行：

```powershell
python -m venv .venv
& .\.venv\Scripts\python.exe -m pip install -r .\adapters\claude\requirements.txt
nuget restore .\execution\solidworks\SolidworksExecution.sln -PackagesDirectory .\execution\solidworks\packages
& "C:\Program Files\Microsoft Visual Studio\2022\Community\MSBuild\Current\Bin\MSBuild.exe" .\execution\solidworks\SolidworksExecution.sln /t:Build /p:Configuration=Release
```

若 SolidWorks 不在默认目录，构建前设置 `$env:SOLIDWORKS_INSTALL_DIR`，例如 `D:\Program Files\SOLIDWORKS Corp\SOLIDWORKS`。MSBuild 的 BuildTools 路径也应按本机实际安装位置调整。

## WorkBuddy 注册

在 `~/.workbuddy/mcp.json` 的 `mcpServers` 中合并以下条目，不要覆盖其他服务：

```json
"MCP_Solidworks_Mechdog": {
  "command": "D:\\MCP_Solidworks_Mechdog\\MCP_Solidworks_Mechdog\\.venv\\Scripts\\python.exe",
  "args": [
    "D:\\MCP_Solidworks_Mechdog\\MCP_Solidworks_Mechdog\\adapters\\claude\\server.py"
  ],
  "cwd": "D:\\MCP_Solidworks_Mechdog\\MCP_Solidworks_Mechdog\\adapters\\claude",
  "env": {
    "PYTHONIOENCODING": "utf-8",
    "PYTHONUTF8": "1",
    "EXECUTION_BASE_URL": "http://localhost:5001",
    "EXECUTION_EXE_PATH": "D:\\MCP_Solidworks_Mechdog\\MCP_Solidworks_Mechdog\\execution\\solidworks\\SolidworksExecution\\bin\\Release\\MCP_Solidworks_Mechdog.exe"
  }
}
```

修改配置后，在 WorkBuddy 的连接器管理页面打开“自定义连接器”，对 `MCP_Solidworks_Mechdog` 点击“信任”。修改 `server.py` 后需要重新连接，MCP adapter 不支持热重载。

## 离线验证

```powershell
& .\.venv\Scripts\python.exe .\compiler\solidworks\pycompiler\tests\test_compiler.py
& .\.venv\Scripts\python.exe .\compiler\solidworks\pycompiler\tests\test_ir_schema_contract.py
& .\.venv\Scripts\python.exe .\cad-planner\drawing\tests\test_draw_contract.py
& .\.venv\Scripts\python.exe .\adapters\claude\tests\test_schema_contract.py
& .\.venv\Scripts\python.exe .\adapters\claude\tests\test_execution_client_http.py
& .\.venv\Scripts\python.exe .\adapters\claude\tests\test_compare_guards.py
& .\.venv\Scripts\python.exe .\adapters\claude\tests\test_assembly_reader_source.py
& .\.venv\Scripts\python.exe .\adapters\claude\tests\test_execution_diagnostics.py
& .\.venv\Scripts\python.exe .\adapters\claude\tests\test_assembly_write_contract.py
& .\.venv\Scripts\python.exe .\adapters\claude\tests\test_geometry_fidelity_contract.py
& .\.venv\Scripts\python.exe .\adapters\claude\tests\test_ir_tools.py
```

离线测试通过不代表 SolidWorks COM 行为已验证；真实几何操作仍必须在目标 SolidWorks 版本上回归。

## Release 策略

- 首个正式 Release 为 `v0.1.0`，在 C# 构建和首轮回归通过后发布。
- 不是每个 commit 都发布；只有经过测试、可安装、可回滚的版本才发布。
- 修复递增 patch，新增兼容能力递增 minor，破坏性契约变更递增 major。
- Release 必须附构建产物、SHA-256、测试报告、已知限制和回滚说明。

## License

Original upstream code: Copyright © 2025–2026 Çağatay Bakan.

This fork remains licensed under the [GNU Affero General Public License v3.0](./LICENSE). See the upstream `CLA.md` only for contributions submitted back to the original project. SolidWorks interop assemblies and other third-party components retain their own licenses and redistribution terms.
