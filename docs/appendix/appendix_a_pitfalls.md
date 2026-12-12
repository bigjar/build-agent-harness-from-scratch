# 附录 A：Agent Harness 排坑与反模式手册

> 本手册浓缩了构建与运维生产级 Agent Harness 过程中最高频的 13 类真实故障，按**「症状 → 根因 → 确定性修复 → 回归测试验证」**四栏速查排列，适合作为团队日常排错案头指南。

---

## 一、循环与协议类故障

### 1. API 偶发 HTTP 400：`tool_call_id` 缺失或不匹配
- **症状**：长对话压缩、运行中插话（Steering）或中断恢复后，下一次请求直接被模型 API 报 `400 Bad Request: An assistant message with 'tool_calls' must be followed by tool messages responding to each 'tool_call_id'`。
- **根因**：
  1. 滑动窗口或 Compaction 切分点恰好落在 `Role.TOOL` 上，拆散了 `ASSISTANT(tool_calls)` 与其响应；
  2. 在一批 `tool_calls` 还没全部执行完前就强杀进程或往中间插入了 `User Steering` 消息。
- **确定性修复**：
  - Compaction 切分时强制向前对齐到非 `Role.TOOL` 边界（见 `mini_harness/compaction.py:compact_history`）；
  - Steering 消息只能在本批所有 `ToolResult` 追加完毕后、下一步请求前注入（见 `mini_harness/loop.py`）；
  - 恢复持久化的 Rollout 时做完整性扫描，为孤立的 `tool_call` 补齐占位错误结果或回退至完整检查点。

### 2. 工具报错后 Agent 陷入死循环，连续 10 次传一模一样的错误参数
- **症状**：费用飙升、用户界面长时间刷屏相同报错直到触及 `max_steps`。
- **根因**：错误信息过于模糊（如仅返回 `"Error"`），且运行期没有重复调用检测器。
- **确定性修复**：
  - 所有工具报错改写为 `ERROR [code]: what happened + Hint: next action` 三段式 ACI 提示（第 4 章）；
  - 挂载 `LoopGuard` 滑动窗口指纹检测，相同失败调用达到 3 次时触发软熔断纠正或硬熔断交接人工（第 13 章）。

---

## 二、成本、缓存与上下文类故障

### 3. Prompt Cache 命中率长期低于 20%，账单比预期贵 5–8 倍
- **症状**：多轮任务里 `cached_input_tokens` 几乎为 0，首字延迟（TTFT）随步数线性暴涨。
- **根因排查清单**：
  1. System Prompt 里混入了每秒变化的时钟、随机 Request ID 或实时 Git 状态；
  2. 工具 Schema 列表每次请求顺序不稳定（字典/集合无序遍历）；
  3. 每步动态增删工具集合，或每步都裁剪早期历史消息；
  4. 在同一活跃循环内来回切换不同模型。
- **确定性修复**：
  - 在 `Provider` 层强制对工具按名称排序，并用 `PromptCacheTracker` 写一条单元测试断言前缀断裂点（第 3、7 章）；
  - 实时状态与活跃计划统一放入末尾动态尾注（`ContextAssembler`）；
  - 裁剪与压缩改为“78% 高水位触发 → 清回 40%”滞回策略，绝不逐轮微改历史（第 8 章）。

### 4. 模型标称 200K 上下文，但跑到 80K 就开始遗忘核心规范
- **症状**：后半程无视 `AGENTS.md` 规范、重复读取刚读过的文件、补丁质量明显下降（Context Rot）。
- **确定性修复**：
  - 严控单次工具输出上限（头尾双保留截断 + 大日志落盘，第 4、6 章）；
  - 超过 4 轮前的旧工具输出及时执行 Tier-1 Pruning 替换为单行存根（第 8 章）；
  - 将大范围代码调研委派给独立只读 Subagent，隔离探索噪音（第 12 章）；
  - 将任务清单外化并在尾部 `<active_plan>` 持续刷新，利用近因偏置锚定目标（第 7 章）。

---

## 三、代码编辑与 Shell 执行类故障

### 5. 代码编辑频繁失败或把长文件截断破坏
- **症状**：模型用整文件覆盖输出 `# ... rest unchanged ...`，或者标准 Unified Diff 总是因为行号差 1 行被 `patch` 拒绝。
- **确定性修复**：
  - 彻底禁用整文件重写修改已有大文件；
  - 采用无行号上下文 `apply_patch`（三层模糊匹配 + 两阶段内存预演原子提交）或带 `expected_digest` 乐观锁的 `search_and_replace`（第 5 章）。

### 6. Shell 命令静默卡死直到超时，且超时后端口依然被占用
- **症状**：执行 `git log`、`npm run dev` 或 `pytest` 后无响应，超时杀死后再次测试报 `Address already in use`。
- **确定性修复**：
  - 统一注入非交互环境变量：`CI=true`、`PAGER=cat`、`GIT_PAGER=cat`、`GIT_TERMINAL_PROMPT=0`、`NO_COLOR=1`；
  - 区分一次性命令与后台持久会话（`ManagedSession` / PTY）；
  - 启动子进程使用独立进程组（`start_new_session=True`），超时时用 `os.killpg` 清理整棵进程树（第 6 章）。

---

## 四、安全、扩展与多智能体类故障

### 7. 前缀白名单被 `&&` / `;` / 管道轻松绕过
- **症状**：白名单放行了 `git status`，结果 `git status && curl ...` 没经人工审批就被自动执行。
- **确定性修复**：在 `PrefixRuleEngine` 中任何包含 `&&`、`||`、`;`、`|`、`` ` ``、`$(`、`>`、`<` 或换行符的复合/重定向命令一律禁止走白名单、强制降级 `ASK`（第 10 章）；并在内核层叠加 OS 沙箱（默认断网 + 仅工作区可写）。

### 8. 宿主机 API Key / 云凭证意外泄露进模型上下文与日志
- **症状**：Agent 跑了一次调试命令打印环境变量，或读取了 `.env` 文件，敏感密钥出现在对话记录与云端 Trace 中。
- **确定性修复**：
  - 子进程环境采用最小白名单继承，严禁透传宿主机全量 `os.environ`；
  - 注册确定性 `PreToolHook` 硬拦截 `.env` / `~/.ssh` / `~/.aws` 读取；
  - 注册 `PostToolHook` 对工具输出与 Trace 统一执行正则密钥脱敏（第 11 章）。

### 9. 接入几十个 MCP 工具后，首轮 Token 暴涨且频繁选错工具
- **症状**：还没开始干活就已经占用 30,000+ Token，模型总把同名或相似工具搞混。
- **确定性修复**：启用 `LazyToolIndex` 懒加载按需激活，或采用固定的 `search_mcp_tools` + `call_mcp_tool` 元调用器模式（同时保住 100% 静态前缀 KV Cache，第 11 章）。

### 10. 多个并行 Subagent 编辑同一个仓库互相覆盖，或陷入互审死循环
- **症状**：两个 Worker 都报告测试通过，但最终磁盘上只剩其中一个人的改动；或者 Coder 与 Reviewer 来回打回十几轮烧光配额。
- **确定性修复**：只读调研可共享工作区；只要有 $\ge 2$ 个编辑型 Worker，必须用 `SharedTaskBoard` 强制路径所有权租约 + `git worktree add` 隔离目录与分支，并配置 `StallMonitor` 限制最大互审轮次与团队总预算（第 12 章）。

---

## 五、调试、评测与私人云端运维类故障

### 11. 线上偶发 Bug 无法本地复现，排错像开盲盒
- **症状**：重跑模型每次轨迹不同，改代码无法确认是否真正修好原问题。
- **确定性修复**：全面引入 `RecordReplayProvider`，把真实故障录制为 `cassette.json` 磁带，接入 CI 做 0 费用、毫秒级离线回归与 Prompt 漂移校验（第 13 章）。

### 12. 评测分数虚高，上线后却漏洞百出
- **症状**：离线跑分高达 90%，用户真实使用却频频翻车。
- **根因**：评测容器泄露了测试集文件被 Agent 偷看或篡改；仅靠 1 次采样看运气；只盯通过率不管步数、费用和安全红线。
- **确定性修复**：隐藏验收测试在 Agent 退出后外部注入；至少 $n \ge 3$ 次重复采样计算无偏 `pass@1`；建立“通过率 + 步数 + 缓存命中率 + 安全拦截率”五维记分牌，并持续把线上真实失败案例补充进私有回归集（第 14 章）。

### 13. 私人云端 Agent 夜间 Cron 失控刷爆账单，或审批长期阻塞进程
- **症状**：配置错误的 Webhook/Cron 反复触发烧掉数十美元；或夜间等待主人审批把容器和内存一直占满直至 OOM。
- **确定性修复**：网关层强制接入 `TriggerDeduplicator` 幂等防重 + `BudgetCircuitBreaker` 小时/日级硬性美元熔断；所有需远程确认的高危操作通过 `SuspendedApprovalStore` 落盘挂起并释放进程，待次日手机确认后从 Rollout 恢复续跑（第 16 章）。
