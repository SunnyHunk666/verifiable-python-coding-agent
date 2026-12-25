# local_run —— 本地跑 agent，拿全量过程指标

不走评测 harness。一个进程跑完，指标直接读内存对象，沙盒保留在磁盘上。

## 为什么单独开一块

`evals/run_eval.py` 那条链路是为了「超时能强杀卡死的 agent」而设计的，代价是：

| 设计 | 带来的问题 |
|---|---|
| 任务丢进子进程（`task_worker.py`） | 指标要在子进程拍平成 JSON、父进程再还原 —— **实测 trace 只留下 12 次工具调用，`mc.tool_calls` 却是 25** |
| 沙盒用 `TemporaryDirectory` | **跑完即删**，想事后补判分都没机会 |
| trace 增量刷盘（`_spawn_trace_writer`） | 为了抗强杀引入的线程 + fsync，正常跑完时是纯开销 |

本地跑把整条链路压平：**指标在内存里读，沙盒留着，没有序列化往返。**

## 用法

```bash
# 列出所有生成任务
python evals/local_run/run.py --list

# 跑一个任务（沙盒默认保留）
python evals/local_run/run.py pytest-dev__pytest-5787

# 跑完删掉沙盒
python evals/local_run/run.py pytest-dev__pytest-5787 --no-sandbox
```

> Windows 下如果中文输出乱码，前面加 `PYTHONIOENCODING=utf-8`。

## 产出

```
evals/local_run/runs/<task_id>/
├── sandbox/        ← 跑完的现场，保留 —— 事后补断言、diff agent 改了什么
├── metrics.json    ← 全部指标（见下）
├── trace.jsonl     ← 逐步轨迹，每行一个 LLM 轮次
└── final_text.md   ← agent 的最终答复
```

## 指标口径

### 核心三项

| 指标 | 算法 | 说明 |
|---|---|---|
| `tool_error_rate` | `tool_errors / tool_calls` | **含安全层拦截**，会虚高，见下 |
| `real_tool_error_rate` | `real_failures / tool_calls` | **剔除安全拦截后**的真实错误率 |
| `hallucination_rate` | `hallucinated_tools / tool_calls` | 调用了不存在的工具 |
| `loop_detected` | `MetricsCollector.detect_loop()` | 三类信号任一命中 |

### 为什么要把「安全拦截」摘出来

`tool_errors` 把**安全层挡下的调用**（`exit_code: -2`、`[Safety]` / `[CONFIRM]`）
也算成错误。但语义上那不是 agent 犯错，是策略拦下的动作。混在一起算，
`tool_error_rate` 会虚高，而且评审时说不清这个数代表什么。

所以 `metrics.json` 里有 `error_breakdown`：

```json
"error_breakdown": {
  "safety_blocked": 0,
  "real_failures": 3,
  "safety_blocked_by_name": {},
  "real_failures_by_name": {"read": 3}
}
```

**注意**：拦截数高度依赖沙盒路径和当时的规则配置。
同一个任务两次跑，错误构成可能完全不同（实测 5787 评测跑是 4 次拦截、
本地跑是 0 次拦截 + 3 次 `read` 真失败）。**跨运行比较错误率要先确认口径一致。**

### 重复失败（`repeated_tool_failures`）

数「**同一个定位参数**反复失败」的次数，用来验证报错文案有没有让模型收敛。

和 `tool_errors` 的区别：那边是「错了几次」，这边是「**同样的错重复了几次**」。
后者才是「报错没讲清楚」的证据 —— 第 1 次失败是不可避免的探索，
第 2 次起才是浪费，所以只把第 2 次起计入 `repeated_tool_failures`。

**口径的关键：按「定位参数」分组，不是按整串 arguments。** 第一版按整串比，
结果恒为 0 —— 因为 5787 的两次失败是：

```
read({"limit": 155, "offset": 421, "path": "/tmp/r620.py"})
read({"limit": 160, "offset": 421, "path": "/tmp/r620.py"})
        ↑ limit 变了，整串就不相等
```

但模型的意图明明是**同一次重试**：它以为参数不对，微调了 limit。
真正不变的 `path` 恰恰是错的。所以 key 取「能定位资源的那个参数」
（read/write/edit/ls/find/grep → `path`，bash → `command`，search → `query`），
忽略 `limit`/`offset` 这类分页微调参数。

```json
"repeated_failure_groups": 1,
"repeated_tool_failures": 1,
"repeated_failure_detail": [
  {"tool": "read", "args": "path=/tmp/r620.py", "count": 2}
]
```

### 交叉验证字段（排查埋点用）

```json
"tool_calls": 26,
"trace_tool_calls": 26,
"metrics_consistent": true
```

`tool_calls` 是内存标量，`trace_tool_calls` 是 trace 里数出来的投影。
**两者不等 = 埋点本身丢调用**（挂错步 / 静默丢弃）。

实测 5787 本地跑：`26 == 26` ✅ —— 说明埋点没问题，
评测侧那个 `25 vs 12` 的丢失发生在**子进程 / JSON 序列化环节**，不在 collector。

### `iterations` 的坑

`iterations=0` **不代表「没迭代」**。

`_run_goal_eval` 的循环是「设 `_goal_iteration` → `flow.run()` → 命中
`max_steps` 就 `break`」，而 `iterations += 1` 在 `break` **之后** —— 所以
「第一轮就跑满步数上限」的任务，`iterations` 会停在 0。

实测 5787：`iterations=0` / `outcome=max_steps` / 240s / 50 步 / 26 次工具调用
**全部发生在 iteration 0 里**。判读效率看 `steps` 和 `outcome`，别只看 `iterations`。

## 事后补 pass/fail

**判分只读磁盘状态，不参与 agent 运行** —— 所以随时能补，agent 一个 token 都不用重烧。

`run.py` 会尝试调 `task.grade(sandbox, "")`。降维任务自带 `assertions`，
所以通常跑完就有 pass/fail。没有判分器的任务会返回 `passed: null`，不报错。

想自己写判分，直接对 `sandbox/` 跑一个脚本就行：

```python
# 随便起个文件，判 sandbox 里的结果
from pathlib import Path
sandbox = Path("evals/local_run/runs/<task_id>/sandbox")
src = (sandbox / "chained_exception_serialization.py").read_text()
assert "chain" in src
```

**能补结果，补不了过程** —— 但过程指标第一次跑就已经存进 `metrics.json`
和 `trace.jsonl` 了，所以两边都不丢。

## 和评测框架共享的部分

`run.py` 复用 `run_eval.make_real_runner()`，不重写。它已经处理好了：

- `chdir` 到沙盒（`finally` 恢复）
- 注入 `shared["metrics_collector"]`
- 从 `get_client()` 的 token 累加器取差值 → `tokens_input/output`
- 设置 `shared["_goal_iteration"]`（`create_agent.run_goal` **不设置**，
  所以交互模式跑出来的 trace 每步 iteration 都是 0）

**这里只重写「怎么读指标」这一半** —— 框架那份读不全（见开头表格）。
