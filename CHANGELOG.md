# Development history

This is a retrospective of the desktop sync tool. Dates below refer to original development milestones. The first public source snapshot was prepared on 2026-12-07. The Claude extension has its own version sequence.

| Date | Version or milestone | Change | Basis |
| --- | --- | --- | --- |
| 2026-11-06 | 1.0 baseline (retrospective label) | Windows and Apple Silicon packages collected local chats, merged histories and exposed shared context to Codex and WorkBuddy. The original sync loop ran every 60 seconds. | Dated project handoff and original package revision date. The embedded version of that first package could not be verified. |
| 2026-11-11 | 1.3.0 | Added Devin Desktop transcripts and a Devin Local reader rule. Windows and Mac cross-device sync was exercised during this phase. | Handoff and preserved macOS bundle version. |
| 2026-11-16 to 11-23 | 1.5 | Introduced background and project distillation via a locally signed-in Codex CLI, with a configurable API fallback. Added backups for accepted updates. | Dated handoff. |
| By 2026-11-23 | 1.5.1 | Published a shared-context pointer to Antigravity. Project notes record a Windows readback of the profile, project and archive. | Dated handoff and readback report. |
| 2026-11-26 to 11-27 | 1.6.1 | Added cross-platform Antigravity transcript collection, revised the desktop UI and exposed per-batch distillation progress. | Preserved Windows package, release notes and handoff. |
| 2026-11-29 | Claude extension 1.0.0 | Added a local MCP interface for project discovery, paged reads, history search and opt-in append-only handoffs. | Extension manifest and protocol fixture tests. |
| 2026-11-30 | 1.7.0 | Moved the primary UI to a loopback browser dashboard. Retained the classic Tk interface. | Dated handoff describing both packages and smoke tests. |
| 2026-11-30 | 1.7.1 | Revised macOS process lifetime after early exits. Distinguished a page request error from a stopped service and logged exit reasons. | Preserved package and incident handoff. Subsequent native Mac verification was pending. |
| 2026-11-30 | 1.8.0 | Added a usage dashboard. The private build exercised desktop quota readers on Windows. OpenRouter with a live key and the packaged Mac build still needed independent verification. | Preserved Windows and macOS packages and handoff. |
| 2026-12-07 | Public source edition of 1.8.0 | Unified the matching platform sources, provided a blank profile, removed seeded conversation loading and private migration identifiers, and added reproducible fixture tests. The public quota page uses service links and an optional user-supplied OpenRouter key. | Source comparison and tests described in the README. |
| 2026-12-11 | 1.9.0 | Added optional layered memory, draft activation, incremental distillation, fact matching and filters for repeated automated prompts. Preserved single-file profiles. | Windows desktop package and source comparison against 1.8.0. |
| 2026-12-11 | 1.9.1 | Added Claude Code and Gemini CLI transcripts, Orca session and bot labels, and detection of copied conversation prefixes during distillation. Added a dashboard icon. The public usage panel links to Claude settings. | Matching Windows and macOS application sources. |

The retained records do not establish separate versioned releases for every minor number. A Gemini web export adapter is a proposed follow-up.


## Public source packaging

The 1.8.0 source archive supplied the missing Claude extension entry point, its original integration tests and the cross-platform test workflow. The desktop updates are separate imports of preserved milestones. Git commit dates reflect the imports. Neither the private profile nor packaged runtimes are included.

The public build keeps automatic distillation and automatic acceptance off by default. It uses usage-page links instead of reading desktop login sessions. These differences from the private desktop builds are intentional.
