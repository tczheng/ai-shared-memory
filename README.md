# AI Shared Memory

A local-first conversation archive for people who switch between AI assistants and computers. Keep project state in Markdown, merge conversations in a synced folder, and let Claude Desktop look up where another assistant left off.

**Desktop source 1.9.1 · Claude Desktop extension 1.0.0**

[中文快速上手](#中文快速上手) · [Development history](CHANGELOG.md) · [Claude extension setup](claude-desktop/README.md)

## Try it with synthetic data

From the repository root, use Python 3.11 or later. The core uses the Python standard library. The tests use a temporary home directory and temporary sync folders.

```shell
python -m unittest discover -s tests -v
```

The end-to-end test imports two revisions of a fictional conversation through the CLI, syncs them again and searches for a phrase in the newer revision. A separate test starts the Claude extension over stdio when Node.js is available.

## How it works

| Component | Responsibility |
| --- | --- |
| Local collectors and export importer | Read supported local transcript formats or official ChatGPT and Claude exports. |
| Device snapshots | Each machine publishes its own snapshot to a private synced folder. A merger uses conversation IDs and content fingerprints to reconcile copies. |
| Local search view | Builds a catalog and readable Markdown and HTML on each machine. The archive survives the disappearance of an imported source. |
| Project memory | Stores a shared profile and individual project notes. Optional distillation proposes updates from new conversations. |
| Claude Desktop extension | Looks up the profile, project notes and archived text on demand. Optional handoff writes append a dated note to an existing project. |

Local sources include Codex, WorkBuddy, Devin Desktop, Claude Cowork, Claude Code, Gemini CLI, Grok Bot and Antigravity where their expected local formats are available. Orca labels are matched to native Codex and Claude Code transcripts using local session metadata. Recognized bot sessions are excluded from distillation. Gemini web exports remain a separate feature request. The desktop interface is in Chinese.

## 中文快速上手

1.9.1 新增 Claude Code 和 Gemini CLI 会话采集。Orca 中运行的 Codex 和 Claude Code 会话沿用原始记录，标注来源。提炼时会跳过已识别的机器人会话，并尝试跳过分支会话中已经处理过的开头。

1. 在 Windows 或 macOS 安装 Python 3.11 或更高版本。图形界面和目录选择器需要 Tk。若要跨电脑同步，在两端安装 Google Drive 桌面版。
2. 在自己的私人同步空间建一个空的 `AI-Shared-Memory` 文件夹，和本代码仓库分开存放。
3. 在源码目录运行以下命令。把示例路径换成该文件夹的实际路径。

```shell
python bridge.py --shared-root "/path/to/AI-Shared-Memory" --no-publish
```

这会启动本机网页控制台，扫描受支持的本地会话和下载目录中的官方导出包，并将会话快照写到所选目录。首次测试可以使用第一节的虚构数据。参数 `--no-publish` 跳过向其他 AI 写入读取规则；会话快照仍会写入同步目录。需要发布规则时移除此参数。命令行也支持单次同步、指定导出文件及全文检索：

```shell
python bridge.py --once --no-publish --shared-root "/path/to/AI-Shared-Memory" --import "/path/to/export.zip"
python bridge.py --search "关键词" --limit 5
```

Claude Desktop 使用同一份共享目录。在项目根目录运行 `python claude-desktop/build.py` 生成扩展包，再按扩展文档安装。查看历史前先在这台电脑完成一次桌面同步。项目和背景可直接读取。

## 分层记忆与隐私

单文件模式继续使用 `profile.md`。如要切换，先备份共享目录，再在其中准备 `memory-draft/core.md`，按需加入 `topics/*.md` 和 `private/*.md`。在控制台检查草稿并点击「启用分层背景」，草稿目录会改名为 `memory`。Claude Desktop 扩展 1.0.0 的背景读取仍使用原来的 `profile.md`。

**私密文件也会随共享目录同步。** 读取指引和背景摘要会略过私密文件，但启用提炼后，程序可能把私密条目、新增对话、最近 30 个项目的摘要和其他项目名称一起交给所选引擎。人工确认只控制建议写入。若有不希望发送的内容，请保持提炼关闭。

## Data and verification

- The selected sync provider receives the profile, project notes and device snapshots, including conversation text and device metadata. Choose a private folder; keep backups of project notes before simultaneous edits.
- The dashboard binds to loopback. Distillation is optional. When enabled, it can send new conversation text, facts from `memory/private/`, up to 30 recent project summaries and other project names to the configured engine. Manual acceptance controls writes after that request. Keep distillation disabled for sensitive data. API keys are stored on the local computer. Suggested edits default to manual acceptance in the public build.
- The public usage page links to provider dashboards and can query OpenRouter with an explicitly supplied key. It does not reuse desktop login sessions.
- The synthetic tests do not verify native installations or live provider accounts. This repository distributes source, without the packaged Python runtimes. Historical desktop observations and outstanding native validation are recorded in the changelog.
