"""架构边界与交易围栏（AST 静态检查）。"""
from __future__ import annotations

import ast
from pathlib import Path

APP = Path(__file__).resolve().parents[1] / "app"
CLOB_ADAPTER = APP / "adapters" / "polymarket_clob.py"

FORBIDDEN_CALLS = {
    "post_order", "post_orders", "create_order", "create_and_post_order",
    "create_or_derive_api_key", "cancel_order", "cancel_orders",
}
FORBIDDEN_NAMES = {"ClobClient"}


def _iter_py(root: Path):
    for p in root.rglob("*.py"):
        if "__pycache__" in p.parts:
            continue
        yield p


def _violations(path: Path) -> list[tuple[str, int]]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    out = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            f = node.func
            if isinstance(f, ast.Attribute) and f.attr in FORBIDDEN_CALLS:
                out.append((f.attr, node.lineno))
            if isinstance(f, ast.Name) and f.id in FORBIDDEN_NAMES:
                out.append((f.id, node.lineno))
        elif isinstance(node, ast.Name) and node.id in FORBIDDEN_NAMES:
            out.append((node.id, node.lineno))
    return out


def test_only_clob_adapter_may_reference_order_transmission():
    offenders = []
    for p in _iter_py(APP):
        if p == CLOB_ADAPTER:
            continue
        for name, line in _violations(p):
            offenders.append(f"{p.relative_to(APP)}:{line} -> {name}")
    assert offenders == [], offenders


def test_walker_detects_injected_violation(tmp_path):
    p = tmp_path / "bad.py"
    p.write_text("def f(client):\n    return client.post_order({})\n", encoding="utf-8")
    assert _violations(p) == [("post_order", 2)]


def test_adapters_do_not_import_services_or_models():
    for p in _iter_py(APP / "adapters"):
        tree = ast.parse(p.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module:
                assert not node.module.startswith("app.services"), f"{p} imports {node.module}"
                assert node.module != "app.models", f"{p} imports models"
            if isinstance(node, ast.Import):
                for a in node.names:
                    assert not a.name.startswith("app.services"), f"{p} imports {a.name}"


def test_only_clob_adapter_imports_py_clob_client():
    offenders = []
    for p in _iter_py(APP):
        if p == CLOB_ADAPTER:
            continue
        txt = p.read_text(encoding="utf-8")
        if "py_clob_client" in txt:
            offenders.append(str(p.relative_to(APP)))
    assert offenders == [], offenders


def test_strategy_prediction_paper_modules_do_not_touch_clob_adapter():
    # 这些模块（当前/未来）不得导入真实下单适配器
    forbidden_targets = ("app.adapters.polymarket_clob",)
    guarded = [p for p in _iter_py(APP / "services") if p.name in (
        "paper.py", "metrics.py", "risk.py", "smart_money.py", "predictions.py",
        "strategy_lab.py", "scan.py", "strategies.py", "backtest.py", "calibration.py",
    )]
    for p in guarded:
        txt = p.read_text(encoding="utf-8")
        for t in forbidden_targets:
            assert t not in txt, f"{p} references {t}"


def test_strategy_prediction_scan_backtest_do_not_import_live_order_path():
    # 策略/预测/扫描/回测/模拟盘不得导入 OrderService 或真实下单适配器
    names = ("predictions.py", "scan.py", "strategies.py", "backtest.py", "paper.py", "metrics.py")
    for p in _iter_py(APP / "services"):
        if p.name not in names:
            continue
        txt = p.read_text(encoding="utf-8")
        assert "app.services.orders" not in txt, f"{p} imports orders"
        assert "py_clob_client" not in txt, f"{p} imports clob sdk"


def _translation_service_calls_without_config(path: Path) -> list[int]:
    """找出 TranslationService(...) 调用中未传 config= 的行号。"""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    out = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        f = node.func
        name = f.attr if isinstance(f, ast.Attribute) else (f.id if isinstance(f, ast.Name) else None)
        if name != "TranslationService":
            continue
        if not any(kw.arg == "config" for kw in node.keywords):
            out.append(node.lineno)
    return out


def test_translation_service_always_receives_config():
    """漏传 config= 会让翻译成本记 0，月度预算统计偏低（07 §4 记账要求）。"""
    offenders = []
    for p in _iter_py(APP):
        # 定义处自身不算调用
        if p.name == "translation.py":
            continue
        for line in _translation_service_calls_without_config(p):
            offenders.append(f"{p.relative_to(APP)}:{line}")
    assert offenders == [], offenders


def test_translation_config_checker_detects_missing_kwarg(tmp_path):
    p = tmp_path / "bad.py"
    p.write_text(
        "TranslationService(session, settings, clock)\n"
        "TranslationService(session, settings, clock, config=cfg)\n"
        "x = TranslationService(session, settings, clock)\n",
        encoding="utf-8",
    )
    assert _translation_service_calls_without_config(p) == [1, 3]
