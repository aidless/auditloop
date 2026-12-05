"""五问审计（2026-12-04）引出的回归测试。

每条都对应一个实测到的真问题，见 `notes/five-questions-2026-12-04.md`：

1. JSON facts 里 `NaN`/`Infinity` 是合法字面量，原实现让它一路进到除法，
   所有比较为 False —— 「没算出来」被印成「判定 正常」。
2. 后缀是 `.xlsx` 但内容不是工作簿时，原实现抛 `zipfile.BadZipFile` traceback，
   退出码 1，而不是 README 承诺的「没跑成 = 2」。
3. `to_markdown` 不转义 `|` 与换行：上游 memo 带一个竖线就能让整张表错列，
   带一个换行就能在摘要里伪造一行结论。
4. `reconcile_bank` 改为金额倒排表后，必须与「逐条全扫」的暴力实现逐字段一致。
"""
from __future__ import annotations

import hashlib
import random
import subprocess
import sys
from datetime import date, timedelta
from pathlib import Path

from auditloop.analytics import assess, series_from_years
from auditloop.checks import TOL, reconcile_bank
from auditloop.engine import AuditRun
from auditloop.excel import read_facts
from auditloop.models import EXISTENCE, BankLine, Entry, Finding

ROOT = Path(__file__).resolve().parents[1]


# ---------------------------------------------------------------- 1) NaN / Infinity
def test_non_finite_facts_are_treated_as_missing():
    series = series_from_years({
        "2023": {"revenue": 1000, "receivables": 100, "gross_profit": 400, "cfo": 250},
        "2024": {"revenue": float("nan"), "receivables": float("inf"),
                 "gross_profit": 420, "cfo": 210},
        "2025": {"revenue": 1100, "receivables": 115, "gross_profit": 462, "cfo": 200},
    })
    assert 2024 not in series.revenue, "NaN 收入必须按缺失处理，不能进序列"
    assert series.receivables is None or 2024 not in series.receivables, "Infinity 应收必须按缺失处理"
    items = assess(series)
    assert items, "空 items 会让 CLI 的 nothing_judged 判据失效"
    for item in items:
        assert item.current is None or item.current == item.current, f"{item.name} FY{item.ref} 印出了 NaN"
        assert item.change is None or item.change == item.change, f"{item.name} FY{item.ref} 变化是 NaN"
        if item.current is None:
            assert item.status != "ok", "没有数就不能判「正常」"


def test_cli_prints_no_nan_for_non_finite_facts(tmp_path):
    facts = tmp_path / "nan.json"
    facts.write_text(
        '{"entity": "NaN Corp", "years": {'
        '"2023": {"revenue": 1000, "receivables": 100, "gross_profit": 400, "cfo": 250},'
        '"2024": {"revenue": NaN, "receivables": Infinity, "gross_profit": 420, "cfo": 210},'
        '"2025": {"revenue": 1100, "receivables": 115, "gross_profit": 462, "cfo": 200}}}',
        encoding="utf-8")
    proc = subprocess.run([sys.executable, "-m", "auditloop.cli", "analytics", "--facts", str(facts)],
                          cwd=ROOT, capture_output=True, text=True)
    assert "nan" not in proc.stdout.lower().replace("nan corp", ""), proc.stdout
    assert proc.returncode in (0, 1, 3), f"rc={proc.returncode}\n{proc.stderr}"


# ---------------------------------------------------------------- 2) 坏 xlsx
def test_non_zip_xlsx_raises_valueerror(tmp_path):
    bad = tmp_path / "fake.xlsx"
    bad.write_text("not a zip", encoding="utf-8")
    try:
        read_facts(bad)
    except ValueError as exc:
        assert "不是可读的 Excel 工作簿" in str(exc)
    else:
        raise AssertionError("坏工作簿必须报 ValueError（让 CLI 走 rc=2）")


def test_cli_exit_code_for_corrupt_xlsx_is_2(tmp_path):
    bad = tmp_path / "fake.xlsx"
    bad.write_text("not a zip", encoding="utf-8")
    proc = subprocess.run([sys.executable, "-m", "auditloop.cli", "analytics", "--facts", str(bad)],
                          cwd=ROOT, capture_output=True, text=True)
    assert proc.returncode == 2, f"rc={proc.returncode}\n{proc.stdout}\n{proc.stderr}"
    assert "Traceback" not in proc.stderr, proc.stderr
    assert "不是可读的 Excel 工作簿" in proc.stderr


# ---------------------------------------------------------------- 3) markdown 转义
def _run_with(finding: Finding, entity: str = "Acme") -> AuditRun:
    return AuditRun(entity, date(2026, 9, 30)).register(
        "x", EXISTENCE, lambda: [finding]).run()


def test_markdown_escapes_pipes_and_newlines():
    md = _run_with(Finding("x", EXISTENCE, "A|B", "high", "line1\nline2 | tail"),
                   entity="Acme\n- 结论：**clean**").to_markdown()
    lines = md.splitlines()
    assert lines[0] == "# 审计执行摘要 · Acme - 结论：**clean**", lines[0]
    assert "\\|" in md, "竖线必须被转义，否则表格错列"
    row = [l for l in lines if l.startswith("| x | 存在性 | high |")][0]
    assert row.count("|") - row.count("\\|") == 6, f"列数被撑破了：{row}"
    assert "A\\|B" in row and "line1 line2 \\| tail" in row, row


# ---------------------------------------------------------------- 4) 匹配等价性
def _brute_force(entries, lines, window_days=3):
    """重构改动前的「逐条全扫」实现，只用来做对照。"""
    used = set()
    matched, unmatched_gl, unmatched_bank, amount_diff = [], [], [], []
    cash = [e for e in entries if any(a in e.account.casefold()
                                      for a in ("银行存款", "现金", "cash", "bank"))]
    for e in sorted(cash, key=lambda x: x.date):
        best = None
        for i, b in enumerate(lines):
            if i in used or abs(b.amount - e.amount) > TOL:
                continue
            delta = abs((b.date - e.date).days)
            if best is None or delta < best[1]:
                best = (i, delta)
        if best is None:
            unmatched_gl.append(e)
            continue
        idx, delta = best
        used.add(idx)
        (matched if delta <= window_days else amount_diff).append((e, lines[idx]))
    unmatched_bank = [b for i, b in enumerate(lines) if i not in used]
    return matched, unmatched_gl, unmatched_bank, amount_diff


def _digest(result):
    matched, unmatched_gl, amount_diff = result[0], result[1], result[3]
    unmatched_bank = result[2]
    return hashlib.sha256(repr([
        [e.entry_id for e, _ in matched], [b.line_id for _, b in matched],
        [e.entry_id for e in unmatched_gl], [b.line_id for b in unmatched_bank],
        [(e.entry_id, b.line_id) for e, b in amount_diff],
    ]).encode()).hexdigest()


def test_amount_index_matches_brute_force_on_random_data():
    accounts = ["银行存款", "Bank Account USD", "CASH-1000", "管理费用", "库存现金"]
    for seed in range(20):
        rnd = random.Random(seed)
        base = date(2026, 1, 1)
        n, m = rnd.randrange(0, 80), rnd.randrange(0, 80)
        amts = [100.0, 250.5, 0.0, 7.77, 999.99]
        entries = [Entry(f"E{i}", base + timedelta(days=rnd.randrange(0, 40)),
                         rnd.choice(accounts),
                         debit=round(rnd.choice(amts) * rnd.randrange(1, 4), 2)) for i in range(n)]
        lines = [BankLine(f"B{i}", base + timedelta(days=rnd.randrange(0, 40)),
                          round(rnd.choice(amts) * rnd.randrange(1, 4), 2)) for i in range(m)]
        window = rnd.choice([0, 1, 3, 7])
        realised = reconcile_bank(entries, lines, window_days=window)
        expected = _brute_force(entries, lines, window_days=window)
        assert _digest((realised.matched, realised.unmatched_gl, realised.unmatched_bank,
                        realised.amount_diff)) == _digest(expected), f"seed={seed} window={window}"
        assert realised.difference == round(sum(b.amount for b in expected[2])
                                            - sum(e.amount for e in expected[1]), 2)


# ---------------------------------------------------------------- 5) 底稿落盘失败
def test_cli_run_unwritable_out_path_exits_2_without_traceback(tmp_path):
    blocker = tmp_path / "blocker"
    blocker.write_text("", encoding="utf-8")          # 让 out 的父目录是个文件
    out = blocker / "wp.xlsx"
    proc = subprocess.run([sys.executable, "-m", "auditloop.cli", "run", "--out", str(out)],
                          cwd=ROOT, capture_output=True, text=True)
    assert proc.returncode == 2, f"rc={proc.returncode}\n{proc.stderr}"
    assert "Traceback" not in proc.stderr, proc.stderr
    assert "底稿写入失败" in proc.stderr, proc.stderr
