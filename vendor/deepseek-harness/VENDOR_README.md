# ICT 内核源码来源

本目录是 DeepSeek Harness 源码的固定副本（当前版本 `dsh-v0.2.3-alpha.3`，commit `841f76d3c51966375ebed9b25512ebce4ac02079`），来源 commit、文件哈希、许可证和排除项分别记录在 `SOURCE.yaml`、`SOURCE_FILES.yaml`、`SOURCE_EXCLUSIONS.yaml`。原始源码文件未修改，ICT 添加这三份清单及本说明。上游主许可证和各依赖许可证均保留。

ICT 的构建运行器应实际导入本目录 `python/sdk/src/deepseek_harness`，并启动本目录源码构建的 `dsh` 运行时；这些文件不是展示性参考。运行时源入口是 `apps/cli/src/bin.ts`，上游命令为 `pnpm dsh`。项目配置和会话使用 ICT 项目独立目录，不读取开发者个人 Harness 配置。

源代码包含全部 workspace 包清单、`pnpm-lock.yaml`、`pnpm-workspace.yaml`、补丁、Python SDK、运行时、Cordis 依赖源码和构建脚本。上游 `engines.node` 为 `^24.22.3 || >=26.13.1`（最低需 Node.js 24.9+，建议升级至 24.22.3+ 或 26.13.1+ 以获得内置 undici 安全修复），包管理器版本由上游 `packageManager` 固定为 `pnpm@11.28.5`。依赖安装与构建仍需执行，不能把源码复制视为已构建的运行时。

不包含 `.git`、`node_modules`、录制会话 snapshots、上游开发 Agent 笔记、数据与办公文件夹具、文档或测试截图。构建所需的产品文本和运行时界面资产仍保留。完整上游快照测试及截图文档检查不能在缺少相应夹具时宣称通过；本项目需要验证自身内核接线与图谱任务。

已逐文件检查内容哈希及内部符号链接，确认 480 份具名包清单的 7,881 项 workspace 依赖都有对应包。升级后需重新执行 `python scripts/bootstrap_harness.py` 安装锁定依赖并编译本机会话持久化模块，再执行 SDK 启动、工具调用、持久化、压缩、预算和图谱构建测试。不得将用户业务数据、模型凭据或运行会话复制进本目录。
