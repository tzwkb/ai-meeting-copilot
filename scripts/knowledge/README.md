# WorldQuant BRAIN 知识库维护脚本

这些脚本只维护本地证据与索引，不提交、修改或删除线上 Alpha。

## 运行环境

抓取和官方快照需要 `requirements.txt` 中的依赖。已连接 cnhkmcp 的 Codex 环境可直接使用：

```bash
/Users/spellbook/.codex/cnhkmcp-venv/bin/python scripts/knowledge/crawl_worldquant_forum.py
/Users/spellbook/.codex/cnhkmcp-venv/bin/python scripts/knowledge/snapshot_brain_official_docs.py
```

若该环境路径不存在，应创建独立虚拟环境并安装 `scripts/knowledge/requirements.txt`，不要把凭据写入仓库。

## 脚本职责

- `crawl_worldquant_forum.py`：通过当前已认证的 BRAIN/Support session 只读归档指定 community topic；默认并发 6，严格按 `topic_id` 过滤，支持 checkpoint 和重试。认证不等于已获批量归档许可，运行者仍须按当前条款确认 express permission。
- `snapshot_brain_official_docs.py`：复制 cnhkmcp 自带的官方 BRAIN 文档与 operator catalog，生成规范化文本、hash registry 和 manifest。
- `classify_worldquant_forum.py`：对归档正文和评论做确定性多标签导航；标签不代表证据权威。
- `validate_worldquant_kb.py`：调用本项目真实 Markdown loader、E5 tokenizer 和 chunker，检查 source span、chunk ID、token 上限、证据标记与论坛引用。

## 默认输出

知识正文位于 `我的知识库/WorldQuant-BRAIN-个人知识库/00–16`。第 10 章和第 16 章是用户确认的个人流程证据，不是平台官方规则。重复的人工复习卡位于 `docs/knowledge-source-notes/`，不参与会议 RAG。原始证据位于知识库的 `_sources/`，后缀不是 `.md`，因此不会与热路径问答文档竞争检索。

提交阈值、Genius、Power Pool、API 配额和资格均为动态规则。刷新后应重新审查差异，不应自动覆盖人工校准的知识正文。
