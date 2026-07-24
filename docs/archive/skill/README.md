# Skill 历史归档

这里保存 2026-07-21 至 2026-07-22 的 Skill 方案、评估和迁移记录。它们用于解释
项目如何从独立 Python Skill 入口收敛为“Codex Skill 控制同一个原生 App”，不再作为当前
开发入口。

当前有效边界：

- 可执行产品仍是项目根目录的 `MeetingCopilot-Debug.app`。
- `bin/copilot` 仍是 Finder、终端及外部 Codex Skill 共用的安全启动和诊断入口。
- Codex 实际加载的 Skill 位于项目外：
  `/Users/spellbook/.codex/skills/ai-meeting-copilot/`。
- 本目录中的历史报告可能提到已经移除的 `listen`、`serve`、`ask`，不得据此启动第二套会议运行时。

| 文件 | 用途 |
|---|---|
| `SKILL.md` | 归档时的项目内 Skill 副本 |
| `2026-07-21-copilot-skill-e2e.md` | 旧独立 Python Skill 方案的历史端到端报告 |
| `2026-07-22-skill-entry-evaluation.md` | Skill 收敛到原生 App 前后的行为评估 |
| `2026-07-22-skill-native-app-entry-design.md` | 单 App、单 Python Service 的入口设计 |
| `2026-07-22-skill-native-app-entry-plan.md` | 上述入口设计的实施计划 |
