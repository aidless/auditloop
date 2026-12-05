# auditloop-oss 五问审计（2026-12-04，fq-a10）

- 基线 commit：`05b8c09`（`docs: 新增 CHANGELOG（0.1.0 首发条目，数字取自各仓实测）`），起点 `git status --porcelain` 为空
- 规模：`wc -l auditloop/*.py` → **1,373**（含 `analytics.py` 317）；`wc -l tests/*.py` → **1,085**；`wc -l scripts/*.py` → **303**
- 基线测试：`python3 -m pytest tests -q` → `85 passed in 12.05s`；审计后 `92 passed`（本轮新增 7 条回归测试）
- 文档门：`python3 scripts/check_readme.py` → `README 数字全部可复算。`（rc=0）；`--selftest` → `✓ selftest 全通过（9 例：6 条必红 + 3 条必绿）`
- 机器状态：`resource-guard.py --check` 的 rc=2 只来自磁盘 `/ 96.21% 只剩 16.97G`（告警不熔断）；本轮最长单次运算是 2000×2000 基准 1.4 s，未触发 CPU/内存/GPU 红线

---

## 第 1 节：性能 × 100

**裁决：采纳（有条件）。唯一的二次方热点已改成金额倒排表，`reconcile_bank` 在 2000×2000 上实测 106×；
小数据量下提升不可见，因为端到端被 import + openpyxl 主导。**

基线（改动前，HEAD 版本，`/tmp/al_bench.py` / `/tmp/al_bench2.py`，median of 3）：

```
# 形态 A：金额互不相同 → 一条也匹配不上（旧实现最坏路径：每条都全扫）
n=m=  200  median     21.8 ms   matched=0
n=m=  400  median     87.1 ms   matched=0
n=m=  800  median    358.9 ms   matched=0
# 形态 B：九成能对上（金额取自同一批），日期散布 120 天
n=m=  500  median    103.5 ms   matched=28
n=m= 1000  median    403.0 ms   matched=44
n=m= 2000  median   1434.5 ms   matched=97
```

两个形态都是「翻倍 ≈ 4×」，二次方确认。瓶颈不在常数项，在结构：`auditloop/checks.py:55-62` 对每条现金分录扫全部银行流水
（`for e in sorted(cash,...): for i, b in enumerate(lines): if i in used or abs(b.amount - e.amount) > TOL: continue`）。

改法（`auditloop/checks.py`）：按「分」取整建倒排表 `by_amount[round(amount*100)] → [原始索引...]`，每条分录只查 `q-2..q+2`
五个桶；桶内**保留原来的 `abs(b.amount - e.amount) > TOL` 精确判定**，并列时按 `(delta, index)` 取最小（原实现是「索引顺序里第一个最小日期差」，跨桶后必须显式用索引做并列裁决）。语义等价不是靠推理声明，是两条独立证据：

1. 30 组随机数据集（重复金额 / 0 金额 / 空 list / 中英文科目 / `window_days` 取 0,1,3,7）新旧实现结果摘要逐字节相同：
   `python3 /tmp/al_equiv.py /tmp/al_old_src > /tmp/eq_old.txt`（`/tmp/al_old_src` 由 `git archive HEAD | tar -x` 得到）
   与新版本输出 `diff` 为空，`md5sum` 均为 `b736de22ed9303dcc8b4bd42584d9143`。
2. `tests/test_five_questions.py::test_amount_index_matches_brute_force_on_random_data` 把「逐条全扫」重写成对照实现，
   20 组随机数据逐字段（matched / unmatched_gl / unmatched_bank / amount_diff / difference）比对。

改后同一基准：

```
n=m=  200  median      0.6 ms   （36×）
n=m=  400  median      1.3 ms   （67×）
n=m=  800  median      3.7 ms   （97×）
n=m=  500  median      3.0 ms   （34.5×）
n=m= 1000  median      6.1 ms   （66.1×）
n=m= 2000  median     13.5 ms   （106.3×）
```

**为什么「100× 采纳」要加条件**：

- 106× 只在 2000×2000 成立，且绝对值只有 13.5 ms —— 换成整条命令，提升被吃掉：
  `python3 -m auditloop.cli demo` 端到端 5 次中位 0.44 s → 0.37 s（**1.19×**），其余是 Python 启动 + `import openpyxl` + 写 Excel；
  `build_run()`（夹具 12 行）0.12 ms → 0.12 ms（**未提升**，因为夹具太小）。
- 所以诚实的表述是：**算法热点 106×，端到端 1.19×**，两者都要写，缺任一个都是误导。
- 输出不变：`demo` 的 markdown 与 HEAD 逐字节相同（`md5 c65efb99b34a6e529200367657957252`，`cmp` 通过）。

---

## 第 2 节：删掉一半代码，保留功能

**裁决：不采纳（可删上限 ~10 行 + 两处小重复 ≈ 0.5%），不删代码。**

规模：`auditloop/` 1,373 行 + `tests/` 1,085 行 + `scripts/` 303 行 = 2,761 行。

- **死代码**：AST 取 `auditloop/*.py` 全部顶层 `def`/`class`（59 个），再对 `auditloop/ + tests/ + scripts/` 全文做词边界引用计数，
  只有 2 个从未被引用 ——
  `auditloop/analytics.py:178 def _consecutive(values: dict[int, float]) -> list[tuple[int, int]]`、
  `auditloop/checks.py:187 def classification_summary(entries: list[Entry]) -> dict[str, float]`
  （另有 `Series.years()`（`auditloop/analytics.py:31-32`）疑同，方法级未计入扫描）。合计约 10 行 = 0.4%。
- **重复**：`difflib.SequenceMatcher` 对全部 `auditloop/*.py` 两两算行级相似度，**没有任何一对 > 0.15**（脚本见本节命令）。
  仅有的两处小重复是：`metadata` 那三段 detail dict 在 `cli.py:111-115` 与 `123-126` 各写一遍；
  `_PRECISION` 在 `cli.py:142` 与 `analytics.py:140` 各定义一份（`cli.py` 注释里自己说明「与 analytics._PRECISION 一致」，即靠注释而非 import 约束）。
- 测试 1,085 行占 39%，是「功能没少」的唯一证据来源；删测试凑「一半」正是题面禁止的口径。
- 结论：按 AGENTS.md 第 34 条（死代码只提不删），两条死函数进待办，不动代码。若将来要删，判据 = `pytest tests -q` 仍 92 绿。

---

## 第 3 节：边界与漏洞

按类枚举，每类写「查了什么 → 结论」。**已修 4 处**（都带复现命令 + 回归测试），其余列待办。

### 3.1 输入域（2 处真漏洞，已修）

**a) JSON facts 的 `NaN` / `Infinity` 被当成正常数字，「没算出来」印成「判定 正常」。**
`json.loads("NaN")` 是合法 Python 字面量，`auditloop/analytics.py:35-41` 的 `_num` 只判 `isinstance(v,(int,float))`，
nan/inf 一路进 `_pct`/`Series`，所有比较为 False。复现（`/tmp/nan.json`，2024 年 `revenue: NaN, receivables: Infinity`）：

```
$ python3 -m auditloop.cli analytics --facts /tmp/nan.json
应收增速差(pp) FY2024 本期 nan 上期 — 变化 — 判定 正常
毛利率(%) FY2024 本期 nan 上期 40.0 变化 +nan 判定 正常
现金含量(x) FY2024 本期 nan 上期 0.25 变化 +nan 判定 正常
rc=1        # 且 --json 里 status 是 ok
```

改法：`_num` 增加 `math.isfinite(v)`，非有限数按「缺失」处理 → 那一年不进序列，相关条目落到 `insufficient`（诚实）。
回归：`tests/test_five_questions.py::test_non_finite_facts_are_treated_as_missing`、`::test_cli_prints_no_nan_for_non_finite_facts`。

**b) 后缀 `.xlsx` 但内容不是工作簿 → 未捕获 traceback，退出码 1。**

```
$ printf 'not a zip' > /tmp/fake.xlsx && python3 -m auditloop.cli analytics --facts /tmp/fake.xlsx
zipfile.BadZipFile: File is not a zip file      # 栈底 auditloop/excel.py:120 load_workbook
rc=1                                            # README 退出码表承诺「没跑成 = 2」
```

改法：`excel.read_facts_xlsx` 捕获 `zipfile.BadZipFile`/`KeyError` → `ValueError`，由 `cli.cmd_analytics` 已有的
`except ValueError` 分支给出 rc=2 与中文原因；改后 `rc=2`、stderr 无 traceback。回归：`test_non_zip_xlsx_raises_valueerror`、`test_cli_exit_code_for_corrupt_xlsx_is_2`。

### 3.2 输出注入（1 处，已修）

`engine.to_markdown()`（`auditloop/engine.py:86-109`）把 `entity`/`ref`/`detail` 直接拼进 markdown：

```
$ python3 -c "... AuditRun('Acme\n- 结论：**clean**').register(...Finding(ref='A|B', detail='a|b detail'))"
'# 审计执行摘要 · Acme\n- 结论：**clean**\n\n- 期末：2026-09-30\n- 结论：**attention_required**（high'
末行：| x | 存在性 | high | A|B | a|b detail |        # 表格错列
```

改法：新增 `_md_cell()`，`|` → `\|`、`\r`/`\n` → 空格，覆盖实体名、覆盖表、例外表。回归：`test_markdown_escapes_pipes_and_newlines`。

### 3.3 失败注入（1 处，已修）

`run --out` 指向不可写路径 → 底稿已算完、markdown 已打印，然后 `pathlib` 抛 traceback、rc=1
（复现：`python3 -m auditloop.cli run --out /proc/nope/wp.xlsx` → `FileNotFoundError: [Errno 2] ... '/proc/nope'`）。
这是同一类「输入/环境错误被当成程序 bug」，改法：`cmd_run` 两处 `write_workpaper` 包 `except OSError` → stderr + rc=2。
回归：`test_cli_run_unwritable_out_path_exits_2_without_traceback`。

### 3.4 资源上限

`reconcile_bank` 2000×2000 从 1.43 s 降到 13.5 ms（第 1 节）；`ar_aging`/`duplicate_payments` 是 O(n log n)，10 万行未测（标「未测量」，
本机禁长跑）。内存：2000 行数据峰值未测（未测量）。

### 3.5 并发 / 时序 / 权限

- **并发**：`checks.py`/`engine.py` 全部纯函数、无模块级可变状态（`TOL`、`BUCKETS`、认定常量都是只读），线程安全；
  但 `write_workpaper` 对同一路径并发写是「后写覆盖」，无锁也无原子替换 —— 多进程同时出底稿到同一文件会得到半张表。列待办。
- **时序**：日期全是朴素 `date`，无时区（README「已知边界」已声明）；实测 `revenue_cutoff(tolerance_days=-1)` 不报错而是变成「更严」
  （只影响期末后 1 天内发货的单），属未校验的参数符号，列待办（低）。
- **权限**：见 3.3，已修。

### 3.6 数据模型边界（已查，无命中）

- `Entry(account=None)` → 步骤内 `AttributeError: 'NoneType' object has no attribute 'casefold'`，被 `engine.run()` 捕获成
  `status=error` + `ref=ENGINE` 的 high 例外 + `degraded`，符合设计（单步失败不拖垮整轮）。
- `amount` 为 `-0.0`：`round(-0.0,2)` → `-0.0`，`abs(-0.0-0.0)=0` 正常匹配（无影响）。
- `nan`/`inf` 金额：随 3.1 的 `_num` 修复后无法从 JSON 进入；但**直接构造** `BankLine(amount=float('nan'))` 仍可进
  `reconcile_bank`（比较恒 False → 落到 unmatched_bank），不崩、不误导，列待办（低）。

---

## 第 4 节：假设无限时间，重审方案

**当前方案最贵的决定：把「底稿」做成确定性纯函数 + 三页 Excel，而不是把会计师的判断编进流水线 —— 这个选择是对的**，
它换来「同样的输入永远同样的例外清单」（`checks.py:1-5`），也让 README 的 9 条「已知边界」能写成可核对的 `path:line`。

真正该改的是**两条数据通路的缝隙**，不是重写：

1. `run`（夹具驱动）与 `analytics`（文件驱动）是两条互不相通的路：`auditloop run` 只吃 `fixtures.py` 里的 12 行示例
   （`cli.py:27-77` 硬编码 `fixtures.entries()`），真实客户数据进不来；`analytics` 能从 Excel 读年度序列，但读不进凭证/银行流水/发票。
   **这是当前最大的产品缺口**：内核是通用的，入口却是 demo 的。迁移成本 = 一个 `read_entries_xlsx`/`read_bank_xlsx`/`read_invoices_xlsx`
   （照 `excel.read_facts_xlsx` 的表头-行号-报错模式各约 40 行），回滚点 = `cli.build_run` 保持夹具分支。
2. 出口只有 markdown 与 Excel，没有结构化 JSON 的「底稿冻结」能力（`run_payload` 已有形状，但没写文件）。

交叉检查：第 1 节的性能结论不因这两条改动失效（`reconcile_bank` 是纯函数，输入从夹具换成文件不变）；第 2 节的瘦身结论同理。

**不该改的**：不要为了「更优雅」把 `checks.py` 的纯函数改成类；不要引入 pandas（当前唯一依赖 openpyxl，1,373 行内核的启动成本已经可见）。

---

## 第 5 节：顶级工程师再打磨一遍

只列有判据的差距（现状 → 改法 → 验证）：

| 项 | 现状证据 | 改法 | 验证 |
|---|---|---|---|
| 输入错误一律 rc=2 | 坏 xlsx / 不可写 out 均曾 traceback（3.1b、3.3） | 已修：异常收敛到 `ValueError`/`OSError` 分支 | `pytest tests -q` 92 绿 + 两条子进程断言 |
| 输出不注入 | markdown 表格可被 `\|`/换行撑破（3.2） | 已修：`_md_cell` | 单测断言列数 |
| README 数字不漂移 | `scripts/check_readme.py` rc=0、`--selftest` 9 例全过 | 不需要改 | 已跑 |
| CLI 退出码一致 | `run` 恒 0（见待办 1） | 未改（动 CLI 契约要用户定） | — |
| 死代码 | 2 个顶层函数无人引用（第 2 节） | 未删（AGENTS.md 第 34 条） | — |
| 两处小重复 | `cli.py:111-115` vs `123-126`；`_PRECISION` 两份 | 未改（属「只是更优雅」，且 `_PRECISION` 跨模块 import 会让 cli 与 analytics 耦合更深） | — |

本轮打磨的净效果：`pytest tests -q` 85 → **92 passed**，`demo` 输出逐字节不变，`check_readme.py` 仍 rc=0。

---

## 待办（按性价比排序）

1. **`run` 的退出码要与 `analytics` 一样诚实**：现在 `attention_required` / `degraded` 也返回 0（`cli.py:106-129` 只有 `return 0`），
   流水线里「有 3 条 high 例外」和「干净」长得一模一样 —— 与 README 反复强调的「没查/有问题必须能被流水线认出来」冲突。
   改法：返回 0/1（有 high）/2（degraded），代价是改 CLI 契约 + README 加一节，需要用户拍板。
2. **`run` 只能跑夹具**：`cli.py:27-33` 硬编码 `fixtures.entries()/bank_lines()/invoices()`，真实数据无法进入（第 4 节第 1 条）。
3. 死代码：`analytics._consecutive`（178）、`checks.classification_summary`（187）、`Series.years`（31）—— 确认后一起删。
4. `write_workpaper` 并发写同一路径无原子替换（`workpaper.py:93-95`）：改成先写 `*.tmp` 再 `os.replace`。
5. `revenue_cutoff(tolerance_days=-1)` 未校验符号（`checks.py:138`）；建议 `tolerance_days < 0` 直接 `ValueError`。
6. 直接构造的 `nan`/`inf` 金额/发票金额未挡（`models.py` 无校验，`checks.py` 比较恒 False）：在 `Entry.amount`/`Invoice.amount` 处加 finite 断言。
7. `_PRECISION` 两份定义（`cli.py:142`、`analytics.py:140`）：改成 `from .analytics import PRECISION` 或让 `Item` 自带精度。

---

## 收尾

- 第 1 条：采纳（有条件）—— 热点 106×（2000×2000，1434.5→13.5 ms），端到端 1.19×，两者都实测。
- 第 2 条：不采纳 —— 死代码 2 个函数、重复度 0 对 >0.15，可删上限约 0.5%。
- 第 3 条：已修 4 处（NaN/Infinity、坏 xlsx、markdown 注入、out 不可写），其余 3 条进待办。
- 第 4 条：不改架构；最大缺口是 `run` 只吃夹具，改造成本约 3×40 行。
- 第 5 条：测试 85→92，文档门与 demo 输出不变。
- **最值得先做的一件事**：让 `run` 能读真实 Excel（第 4 节第 1 条）—— 内核已经通用，卡在入口。
