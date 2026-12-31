# Commit0 得分随时间增长曲线（轨迹离线重放）

内层模型均为 DeepSeek `deepseek-flash`（V4.1-Flash，max thinking）。数据来自 `runs/harbor-ds` 与 `runs/harbor-cc` 已保存的 16 个 Commit0 Harbor trial 轨迹，未重新调用模型。

## 图表

- `figures/commit0-score-over-time-mean4.png`：四题均分（含 sqlparse 的 Pi single 5/10 分钟下界说明）。
- `figures/commit0-score-over-time-mean3.png`：三题均分（flask / duo / trio，全部轨迹无重试覆盖）。
- `figures/commit0-score-over-time-by-task.png`：flask / sqlparse / duo / trio 四个分任务 2×2 曲线。
- `figures/commit0-score-over-time-data.json`：上述曲线的原始数据与终态对照。

## 方法

脚本：`evals/analysis/score_over_time.py`（纯标准库 + Docker）与 `evals/analysis/plot_score_over_time.py`（matplotlib）。

1. **时间轴对齐**：外层 `events.jsonl` 为每次子工具调用记录了 `sub_tool_call` 事件（`created_at` 墙钟 + `actor`），与 `subharness-<actor>.jsonl` 里的工具调用按序对齐，得到每次写入/编辑/Bash 命令相对运行开始的精确时刻。
2. **扣除宿主机休眠中断**：两次 trial（Claude `single` 的 duo、trio）中途宿主机休眠约 50 分钟，墙钟时间出现 >3000s 的纯空洞（其 monotonic 总耗时与扣除空洞后的墙钟一致）。横轴统一使用压缩掉休眠空洞后的**活跃运行时长**（判定阈值：相邻事件墙钟间隔 >600s）。
3. **断网容器内真实重放**：以 Commit0 初始骨架为起点，在 `selforg-c0-base` 离线容器（`--network none`）里按原时间顺序执行全部 bash 命令和 Write/Edit 工具：
   - `pytest` 二进制、`python -m pytest` 秒退置 0；`pip`/`pip3`/`python -m pip`/`curl`/`wget` 秒退置 1；Python heredoc 里顶层的 `subprocess.*` 调用经 AST 剥离；单命令 `timeout -k 1 5` 兜底。因此**不执行网络下载（天然剔除 PyPI 抄包污染），也不跑测试子进程**。
   - 保留真实 shell `cwd`（bash 工具跨调用保持工作目录，`cd` 到子目录后的相对路径写入因此与原始一致）和容器内 `/tmp` 状态。
   - 每次执行后同步落盘到宿主机挂载目录，到 5/10/15/20/25/30 分钟切片；超过进程结束时间的检查点保持最后状态（分数平台期）。
4. **独立离线评分**：每个切片放进新的 `selforg-c0-base` 离线容器，调用官方 `evals/harbor/commit0_grader.py`（先恢复 pristine tests 再逐包跑 pytest，`reward = min(1, passed/denominator)`）。

## 保真度校验（重放到进程结束 vs Harbor 导出的真实终态工作区）

按审计结果把 16 个 trial 分成“干净（无参考包下载复制）”与“污染（下载 PyPI 参考包复制）”两组，重放结果完全分离：

| 分组 | trial 数 | 终态 `.py` 源码字节级一致率 | 重放终态分 vs 官方分 |
|---|---:|---|---|
| 干净 trial（Pi single 4、Claude single 4、Pi hybrid flask/sqlparse/duo、Claude hybrid trio） | 12 | **12/12 全部 100%（0 文件差异）** | **12/12 完全相等** |
| 污染 trial（Claude hybrid flask/sqlparse/duo、Pi hybrid trio） | 4 | 73.4%–91.4%（差异恰为下载复制而未手写的文件） | 离线重放分显著低于抄包后的官方 1.0 |

污染组在离线重放下的分数变化（30 分钟切片即终值）：
- Claude hybrid：flask `1.0 → 0.0`、sqlparse `1.0 → 0.0`、duo `1.0 → 0.319`（这三题官方满分主要来自下载原包复制，自己手写极少）。
- Pi hybrid：trio `1.0 → 0.605`（部分代码手写、部分 sqlparse 文件靠复制）；trio 也是干净 Claude hybrid 拿到 100% 的那组。

唯一需注意的局部缺失：`Pi single` 的 sqlparse 第 2 次尝试覆盖了第 1 次尝试（0–8 分钟）的子进程 jsonl 日志（终态仍 100% 还原，因为第 2 次尝试重写了文件），故其 5/10 分钟切片只包含第 2 次尝试之后的修改（偏低）。因此另附三题均分图。

## 复现

前置条件：本地已有 `runs/harbor-ds/{ds3-single-thinking-max,ds3-hybrid-thinking-max}`、`runs/harbor-cc/{cc-single-max,cc-hybrid-max}` 的 trial 目录、`runs/commit0-tasks/`、Docker 镜像 `selforg-c0-base:latest`。

```bash
# 1. 离线重放与评分（约 5–6 分钟，结果写 runs/score-time/results.json）
PYTHONPATH=. python3 -m evals.analysis.score_over_time --workers 3

# 2. 绘图（matplotlib 仅用于画图，不进入核心包依赖）
uv run --no-project --with matplotlib --index-url https://mirrors.aliyun.com/pypi/simple/ \
  python evals/analysis/plot_score_over_time.py
```

重放容器统一带 `--label selforg-replay=1` 且每次运行后删除；切片评分容器使用 `--rm`，不留长期容器。
