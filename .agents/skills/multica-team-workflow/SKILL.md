---
name: multica-team-workflow
description: 安装、更新或清理 Multica 团队工作流。
---

先预览 python "<技能目录>/scripts/wizard.py" --non-interactive --repo-dir "<目标仓库>" --state-dir "<项目>/.multica/cache/<仓库代号>"。已安装的管理员套件仅更新脚本或指令时，预览和应用都优先追加 --reuse --refresh-nodes 受影响角色（如 qa,test,dispatch），共享脚本须覆盖所有调用方。涉及授权、配置或不确定影响范围时走完整更新。退出 2 展示选项，保留已有参数。按实际 CI 验证基线。仅获准后加 --apply，提交、推送、合并分别授权。说明本机 worktree 用全局 Git 个人身份，不披露凭据。用 Run 和心跳核实上线。
