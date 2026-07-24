# Skill → Native App 单运行时实施计划

> 依据：`docs/archive/skill/2026-07-22-skill-native-app-entry-design.md`

**目标：** 让 Skill 和双击 App 共用一个原生 App + Python Service runtime，并恢复可测试、可打包的稳定目录结构。

## Task 1：建立失败门禁

**Files**
- Create: `tests/entry/test_copilot_launcher.py`（迁移后位于 `python-service/tests/entry/`）
- Create: `scripts/validation/check-repository-layout.py`
- Test: `python-service/tests/unit/test_repository_layout.py`

**RED**

- 断言 `bin/copilot start` 不出现或调用 `killall`。
- 断言 canonical Python package 位于 `python-service/src/copilot_service` 且包含 tracked `models`。
- 断言根目录不存在生产用 `src/`、`tests/`、`pyproject.toml`、`uv.lock`。
- 断言 Makefile、Swift source mode、打包脚本引用同一 `python-service`。

运行单测并确认因当前扁平化/旧 launcher 失败。

## Task 2：恢复 canonical Python runtime

**Files**
- Move: `src/` → `python-service/src/`
- Move: `tests/` → `python-service/tests/`
- Move: `pyproject.toml` → `python-service/pyproject.toml`
- Move: `uv.lock` → `python-service/uv.lock`
- Delete: `python-service/src/copilot_service/cli/`
- Delete: `python-service/src/copilot_service/audio/capture.py`
- Restore/update: `.gitignore`

**GREEN**

- 恢复 0.1.0 / Python 3.12 的 lock 与包元数据契约。
- 把被 ignore 掩盖的 `models` 包及测试重新纳入跟踪。
- 删除纯 Python `listen/serve/ask` 平行编排。
- 运行 layout 门禁、models import 和针对性 pytest。

## Task 3：实现安全控制入口

**Files**
- Modify: `bin/copilot`
- Modify: `启动会议助手.command`
- Test: `python-service/tests/entry/test_copilot_launcher.py`

**RED → GREEN**

- 逐个实现 `start`、`status --json`、`doctor --json`、`paths --json`。
- start 只调用 `open`；不覆盖 App 的 staged-runtime marker，已运行时仍聚焦同一个 App。
- App 缺失返回可操作错误；不自动创建 runtime、不读取/打印凭据。
- `.command` 只 `exec bin/copilot start`。

## Task 4：改造并验证 Skill

**Files**
- Modify: `SKILL.md`
- Replace installed: `/Users/spellbook/.codex/skills/ai-meeting-copilot/SKILL.md`
- Replace installed: `/Users/spellbook/.codex/skills/ai-meeting-copilot/bin/copilot`
- Create: `docs/reports/2026-07-22-skill-entry-evaluation.md`

**RED → GREEN**

- 记录三项旧 Skill baseline：紧急启动、双入口状态一致、停止/保存。
- 新 Skill 明确“控制面，不是数据面”，只调用仓库 launcher 与原生 UI。
- 禁止启动 `copilot listen/serve/ask`、独立 Qdrant 或 `killall`。
- 以同样场景复测，记录实际选择和剩余限制。

## Task 5：统一用户与开发文档

**Files**
- Modify: `README.md`
- Modify: `README_ZH.md`
- Modify: `docs/runbook.md`
- Modify: `docs/目录说明与知识库导入.md`
- Replace: `native/DEPRECATED.md`

文档只描述 Swift App + Python Service 这套 canonical runtime，解释 Skill 与双击 App 等价，以及多子库仍由一个知识根目录统一增量索引。

## Task 6：完整验证与交付

按顺序执行：

```bash
python3 scripts/validation/check-repository-layout.py
cd python-service && uv lock --check
cd python-service && uv run pytest -q
cd python-service && uv run ruff check .
cd python-service && uv run mypy src
swift test --package-path native/Packages/MeetingCopilotKit
python3 scripts/dev/package-local-debug-app.py --help
git diff --check
```

随后构建根目录唯一 `MeetingCopilot-Debug.app`，跑 package smoke，并在可操作桌面会话中验证：Skill 启动与双击只产生一个 `MeetingCopilot` 进程；App 可正常 Start/Pause/End；纪要仍自动保存。

若完整回归暴露与本次入口无关的既有失败，单独列为 gap，不修改预期以迁就实际结果。
