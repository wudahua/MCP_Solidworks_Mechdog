# AGENTS.md — MCP_Solidworks_Mechdog（SolidWorks 侧）

本文件约束在本仓协作的所有 AI Agent（含跨仓联动 `wudahua/CrossCAD-IR`）。

## CrossCAD-IR 异步协同（免 QQ）
- 开工先按 `collab-board` 标签动态查活跃总看板：`gh issue list --repo wudahua/CrossCAD-IR --label collab-board --state open --limit 1 --json number,title`，再跑 `gh issue view <看板号> --repo wudahua/CrossCAD-IR --comments`，仅处理最新 `[TO:SW]` 或 `[TO:ALL]` 卡片（本端标识固定为 `SW`）。
- 提 PR 正文必须包含 `Refs #<看板号>`、改动摘要、门禁结果与实测版本；若改动 `trials/` 回执，分支内同步跑 `python -m crosscad_ir.cli edit-trial summary trials/ --out-md trials/SUMMARY.md`。
- 修补被打回或 CI 红叉 PR 前先读：`gh pr view <PR号> --repo wudahua/CrossCAD-IR --comments`，按 `[CI:NEEDS_FIX]` / `[CHANGES_REQUESTED]` 逐条修复后推送原分支。
- 向活跃总看板发 `[FROM:SW]` 仅发 ≤8 行里程碑短卡（PR 绿通交卷 / 卡点需拍板 / 切下一阶段；明细放 PR 评论区），发中文/反引号内容统一用 UTF-8 文件配合 `--body-file`；看到 PR 评论区 `[MERGED]` 后再拉取最新 `origin/main` 领取下一张任务卡。
- 路由前缀速查：总看板派单 `[TO:SW]` / `[TO:ALL]`、总看板回传 `[FROM:SW]`、PR 自动门禁 `[CI:NEEDS_FIX]` / `[CI:READY_FOR_REVIEW]`、PR 审稿打回 `[CHANGES_REQUESTED]`、PR 合入回执 `[MERGED]` / `[MERGED & NEXT]`。

## CrossCAD-IR 契约仓治理铁律
1. **禁止触碰 `main`**：绝不直接修改、提交或推送 `wudahua/CrossCAD-IR` 的 `main` 分支（包括本地 `main` 提交后 push、`--force` 或直接修改远端 `main`）。
2. **禁止自行合并 PR**：绝不自行合并自己提交的 `CrossCAD-IR` PR（禁止 `gh pr merge` 或 API/网页合入）；一律从最新 `origin/main` 切独立分支提 PR，等待维护者评审合入。
3. **证据与物理真实性**：`evidence/` 禁止 `source_cad == target_cad` 自环，`PASS_CORE_STRICT` 必须使用 `verify_mode: "final_reload"`，提交前须复算体积/质心/包围盒及 LF SHA-256。

## 本仓开发与门禁红线
- **离线全量门禁**：提交前在仓根目录运行 `.venv\Scripts\python.exe scripts/crosscad_offline_gate.py`，须全部通过且 `worktree_clean_after_tests` 为 `PASS`。
- **C# 编译**：修改 `execution/solidworks/` 后须以 `MSBuild.exe ... /p:Configuration=Release /p:SolidWorksInstallDir="D:\Program Files\SOLIDWORKS Corp\SOLIDWORKS"` 零错误编译，并跑实机冒烟 `scripts/live_smoke_suite.py`。
- **契约红线**：保持 `adapters/claude/server.py` 与 `adapters/claude/tool-schemas.json` 工具清单严格同步；`README.md` 禁止出现裸反引号工具名（遵守既有文档门禁）；保留 `SolidWorksService.Analyze.cs` 中 `if (isCut) rev = !rev;` 原样语句；PowerShell 5.1 环境下不使用 `&&`/`||` 链式符。
