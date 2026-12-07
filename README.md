# AI Shared Memory

A local-first conversation archive for people who switch between AI assistants and computers. Keep project state in Markdown, merge conversations in a synced folder, and let Claude Desktop look up where another assistant left off.

**Desktop source 1.8.0 · Claude Desktop extension 1.0.0**  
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

Local sources include Codex, WorkBuddy, Devin Desktop, Claude Cowork, Grok Bot and Antigravity where their expected local formats are available. Web Gemini support is tracked in the changelog. The desktop interface is in Chinese.

## 中文快速上手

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

## Data and verification

- The selected sync provider receives the profile, project notes and device snapshots, including conversation text and device metadata. Choose a private folder; keep backups of project notes before simultaneous edits.
- The dashboard binds to loopback. Distillation is optional. Enabling it sends selected conversation material to the configured engine. API keys are stored on the local computer. Suggested edits default to manual acceptance in the public build.
- The public usage page links to provider dashboards and can query OpenRouter with an explicitly supplied key. It does not reuse desktop login sessions.
- The cross-platform packages contained matching application sources. This repository distributes source, without the packaged Python runtimes. Historical desktop observations and outstanding native validation are recorded in the changelog.
