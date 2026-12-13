import importlib.util
import sys
from contextlib import nullcontext
from pathlib import Path
from types import ModuleType, SimpleNamespace
from uuid import UUID

import pytest

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
A, B, C = (f"https://www.diy.com/departments/{name}.cat" for name in "abc")


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("wap_loop", SCRIPTS / "wap_loop.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["wap_loop"] = module
    spec.loader.exec_module(module)
    return module


def test_queue_keeps_rotation_order_and_follows_the_categories_file() -> None:
    module = _load()

    assert module.reconcile_queue([], [A, B]) == [A, B]
    assert module.reconcile_queue([B, A], [A, B, C]) == [B, A, C]
    assert module.reconcile_queue([B, A, C], [A, C]) == [A, C]


def test_categories_file_saved_with_a_windows_bom_is_read(tmp_path: Path) -> None:
    module = _load()
    path = tmp_path / "categories.txt"
    path.write_text(f"# comment\n{A}\n", encoding="utf-8-sig")

    assert module.read_categories(path) == [A]


def test_rotate_moves_the_visited_category_to_the_back() -> None:
    module = _load()
    state = {"queue": [A, B, C], "last_visit": {}, "current": {"category": A}}

    module.rotate(state, A)

    assert state["queue"] == [B, C, A]
    assert A in state["last_visit"] and state["current"] is None


def test_parser_upgrade_replays_saved_capture_without_recrawling(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    module = _load()
    current = {
        "category": A,
        "profile": str(tmp_path),
        "parser_version": "old-parser",
        "stages_done": ["discover", "crawl", "gate", "llm_audit", "publish"],
        "run_id": str(UUID(int=1)),
        "gate": "failed",
    }
    monkeypatch.setenv("DATABASE_URL", "postgresql://test")
    connection = SimpleNamespace(
        transaction=lambda: nullcontext(),
        execute=lambda *_args: SimpleNamespace(fetchall=lambda: []),
    )
    monkeypatch.setattr(module.psycopg, "connect", lambda *_args: nullcontext(connection))

    def capture(saved, _args, _save):
        assert saved["stages_done"] == ["discover", "crawl"]
        assert "run_id" not in saved

    monkeypatch.setattr(module, "write_capture", capture)
    monkeypatch.setattr(module, "import_and_gate", lambda *_args: (UUID(int=2), "failed"))
    monkeypatch.setattr(module, "llm_audit", lambda *_args: None)
    monkeypatch.setattr(module, "publish", lambda *_args: None)

    module.run_cycle(SimpleNamespace(audit_model=""), {"current": current}, lambda: None)

    assert current["run_id"] == str(UUID(int=2))
    assert current["parser_version"] == module.importer.PARSER_VERSION
    assert current["stages_done"] == ["discover", "crawl", "gate", "llm_audit", "publish"]
