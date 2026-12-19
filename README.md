# Multica 团队工作流

[安装技能](.agents/skills/multica-team-workflow/SKILL.md) · [向导](.agents/skills/multica-team-workflow/scripts/wizard.py) · [自动化检查](.github/workflows/contracts.yml)

## 运行版本与恢复

向导预览只计算版本路径。安装或更新时，脚本和指令模板按内容生成在状态目录下的 `releases/<版本>/`。新版本先检查语法和导入，再整体发布到本机目录。旧目录保留给运行中的任务。检查 Agent 指令里的脚本路径即可核对使用的版本。直接使用开发目录的旧节点保持原调度和串行检查路径，需分别更新执行节点与管理节点才能使用新功能。

- Dev、Review 收尾时运行 `dispatch_runtime.py`，Verify 在写回结果后尝试唤醒现有派单规则。临近定时巡检、规则暂停、已有巡检或权限不足时由原定时任务接管。Dispatch 仍要核对终态、归属、暂停和写入预算。同机同套的 Dev 巡检互斥。
- Dev 记录与候选版本绑定的变更文件。评审和首次验收优先处理较早的重叠工单，报告记为 `wait_overlap`。旧候选或超过 30 分钟无更新的工单不再挡住后续工单。该提示不替代 Git 冲突检查。
- 配额失败后，Dispatch 保留已核实的有效结果，其他任务按原流程释放旧票。存在符合权限、机器和并发条件的备用节点时，可以当轮重新签票。不要手工重跑已消费的票据。合并结果不明时仍需人工核实。

### 验收检查

仅当 `raptoravis/dokiworlds` 的前五条可信命令精确匹配 [检查计划](.agents/skills/multica-team-workflow/scripts/check_runtime.py) 时，后端依赖安装和发布安全测试与前端依赖安装、类型检查及构建并行。两组结束后顺序运行剩余命令。其他命令布局保持串行。每条检查保留原编号、日志和退出码。

首次验收的本机缓存位于状态目录的 `verify-cache/`，有效期 6 小时。环境、工具、依赖清单一致时，同一工单可复用 npm 安装。依赖清单核对文件路径、大小、模式和时间戳，并校验锁文件、关键元数据和执行入口内容。仅接受锁文件声明且指向本仓库指定 SDK 的目录联接。安装生命周期脚本、未知联接或缺失依赖会使复用失效。

完整检查结果仅供配额中断后签发的新票续接。还需核对预检、候选树、评审链、检查配置、前后端依赖、原票据和原始日志摘要。任一项不匹配即重新检查。查看 `run-checks` 返回的 `parallel`、`resumed` 和各项 `reused` 判断实际执行情况。专项验收、交付和合并授权仍独立核验。

验收命令和专项检查都通过后才运行 `finalize`。检查失败时，Verify 复核版本和失败原因，用 `--action report-failure --ticket TICKET --outcome RESULT` 回报一次。首次验收稳定失败用 `reject`，合并后复验稳定失败用 `regression`，环境或证据不足用 `human`。命令会核对原票据、阶段和活动 Run，拒绝覆盖已写入的结果。

### Dev 自测与日志

新版 Dev 在本单目录调用 [dev_checks.py](.agents/skills/multica-team-workflow/scripts/dev_checks.py)，从安装目录读取可信 `checks.json`。执行前后核对活动 Run、票据、工作树和候选版本。命令在独立证据目录下输出 `summary.json` 和按序编号的日志，终端只显示范围、通过数、复用数、失败日志和摘要位置。返工时可从 `candidate.rework_paths` 查看相对上次候选的变动。实现者仍需覆盖用户验收条件和原失败项。

仅匹配现有 dokiworlds 命令布局的普通 Bug 可走精简路径。按改动执行对应的后端 pytest、前端类型检查和单测，保留 CLI、SDK 和契约等后续检查。前端依赖指纹单独存放，Dev 不能生成 Verify 的验收凭据。跨范围缺少对应测试、删除文件、敏感路径、CI 修复、版本冲突、未知配置或超过 16 个文件时执行完整计划。Verify 仍独立验收。

### 模型和推理强度对照实验

默认关闭。可在下次管理员套件预览时用 `--model-trial <JSON路径>` 指定[实验配置](.agents/skills/multica-team-workflow/examples/dev-effort.json)。已有实验随套件更新保留，显式传 `--model-trial off` 关闭。一次只调整 dev、review、deliver、merge 中的一个角色，配置变化后统计自动分开。示例固定模型，比较 xhigh 与 high。更换模型时建议固定推理强度。

Dispatch 先筛选权限、机器、工作树、并发和冷却条件，再按项目范围、实验名和工单 ID 稳定分组。高优先级、返工、敏感和非普通 Bug 排除在对照样本外。Review 和交付还要求候选文件清单可核实。两组没有同时可用的节点时记为 `unavailable`，沿用可用节点，不等待实验名额，不修改共享节点。单节点的配置预览无法证明线上两组均可运行。

交付实验中，普通 Verify 只能交付自己验收的版本，只有独立 Deliver 身份可接手其他 Verify 的验收记录。合并实验中，`awaiting_merge` 仅表示等待确认。Dispatch 复核同一票据、发布版本和实际合入结果后，才将该次合并计为成功。

以下命令在技能目录下离线读取本机清单或统计数据，不调用模型。清单路径和结果目录替换为实际状态目录下的路径。

```text
python scripts/model_trial.py examples/dev-effort.json --inventory <local-node-成员.json>
python scripts/model_trial.py examples/dev-effort.json --results <trial-results目录>
```

每张票据保留一条去重记录，记录匿名工单和票据标识、配置的模型与推理强度、实际耗时、用量和结果。比较两组的中位耗时、输入、输出和缓存读取，同时核对成功数、实际模型不符数、下游有结论的样本数及驳回数。缺报不计为零，尚无下游结论的工单不算通过。结果不自动改变分流比例或授权。
