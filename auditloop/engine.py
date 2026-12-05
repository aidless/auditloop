"""审计执行引擎：把检查编排成有状态的步骤序列。

两条纪律：
1. **单步失败不许拖垮整轮**。审计现场的数据永远有脏行，一步抛异常就终止，
   会计师会以为是软件坏了而不是数据有问题。所以捕获异常、记 status=error、继续。
2. **每一步必须声明它验证的审计认定**。底稿复核时，复核人先看「截止测试做了没」，
   而不是「跑了几个脚本」。
"""
from __future__ import annotations

import traceback
from dataclasses import dataclass, field
from datetime import date
from typing import Callable

from .models import Finding, StepResult, counts_as_high, severity_rank


@dataclass
class Step:
    name: str
    assertion: str
    fn: Callable[[], list[Finding]]
    rows: Callable[[], int] | None = None


def _md_cell(value: object) -> str:
    """markdown 表格单元格里不许出现 `|` 与换行。

    上游 memo / 客户名 / 主体名带一个竖线就让整张表错列，带一个换行就能在摘要里
    伪造出一行「结论：clean」（实测见 notes/five-questions-2026-12-04.md）。
    底稿正文不进 Excel，所以这里只处理 markdown 输出。
    """
    return str(value).replace("|", "\\|").replace("\r", " ").replace("\n", " ")


@dataclass
class AuditRun:
    entity: str
    period_end: date
    steps: list[Step] = field(default_factory=list)
    results: list[StepResult] = field(default_factory=list)

    def register(self, name: str, assertion: str, fn: Callable[[], list[Finding]],
                 rows: Callable[[], int] | None = None) -> "AuditRun":
        self.steps.append(Step(name, assertion, fn, rows))
        return self

    def run(self) -> "AuditRun":
        self.results = []
        for step in self.steps:
            r = StepResult(name=step.name, assertion=step.assertion)
            try:
                r.findings = list(step.fn() or [])
                r.rows_examined = step.rows() if step.rows else 0
            except Exception as exc:  # noqa: BLE001 —— 故意捕获全部，单步失败不终止整轮
                r.status = "error"
                r.error = f"{type(exc).__name__}: {exc}"
                r.findings = [Finding(
                    check=step.name, assertion=step.assertion, ref="ENGINE", severity="high",
                    detail=f"该程序执行失败，需人工补做：{r.error}")]
                r.trace = traceback.format_exc(limit=3)
            self.results.append(r)
        return self

    # ---- 汇总 ----
    @property
    def findings(self) -> list[Finding]:
        return [f for r in self.results for f in r.findings]

    @property
    def high(self) -> list[Finding]:
        # 判定走 counts_as_high：认不出的严重度按 high 处理（fail-closed）。
        # 原先这里是 `== "high"` 精确匹配，一个 `critical` 就能让「high 例外 0 条」
        # 与「结论：clean」并排印在同一张摘要上。
        return [f for f in self.findings if counts_as_high(f.severity)]

    @property
    def status(self) -> str:
        if any(r.status == "error" for r in self.results):
            return "degraded"
        if self.high:
            return "attention_required"
        return "clean"

    def by_check(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for f in self.findings:
            out[f.check] = out.get(f.check, 0) + 1
        return out

    def coverage(self) -> list[tuple[str, str, str, int]]:
        """(程序, 认定, 状态, 例外数) —— 底稿第一页。"""
        return [(r.name, r.assertion, r.status, len(r.findings)) for r in self.results]

    def to_markdown(self) -> str:
        lines = [
            f"# 审计执行摘要 · {_md_cell(self.entity)}",
            "",
            f"- 期末：{self.period_end}",
            f"- 结论：**{self.status}**（high 例外 {len(self.high)} 条）",
            "",
            "| 程序 | 认定 | 状态 | 例外 |",
            "| --- | --- | --- | ---: |",
        ]
        for name, assertion, status, n in self.coverage():
            lines.append(f"| {_md_cell(name)} | {_md_cell(assertion)} | {_md_cell(status)} | {n} |")
        if self.findings:
            lines += ["", "## 例外清单", "", "| 程序 | 认定 | 严重度 | 对象 | 说明 |", "| --- | --- | --- | --- | --- |"]
            for f in sorted(self.findings, key=lambda x: (-severity_rank(x.severity), x.check)):
                lines.append(f"| {_md_cell(f.check)} | {_md_cell(f.assertion)} | {_md_cell(f.severity)} | "
                             f"{_md_cell(f.ref)} | {_md_cell(f.detail)} |")
        failed = [r for r in self.results if r.status == "error"]
        if failed:
            # 失败追踪必须出现在交付物里：只有 status=error 一行时，
            # 复核人无从判断是数据脏还是程序 bug，只能重跑一遍。
            lines += ["", "## 失败程序追踪", ""]
            for r in failed:
                lines += [f"### {r.name} · {r.error}", "", "```", (r.trace or "(无追踪)").strip(), "```", ""]
        return "\n".join(lines)
