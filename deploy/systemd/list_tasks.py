"""Показывает каталог задач проекта и состояние пользовательских таймеров."""

import ast
import json
import subprocess
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[2]
COMPOSITE_TASKS = {"market_orders_run", "market_status_from_db_run", "migration_data_to_hang_run"}
TASK_TIMER_ALIASES = {"funnel_sales": ("start-vector-funnel-sales.timer", "start-vector-funnel_sales.timer")}


def read_descriptions() -> dict[str, str]:
    """Читает бизнес-описания задач из реестра без запуска его импортов и API-клиентов."""
    source = (PROJECT_ROOT / "src_oop" / "tasks_registry.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    for node in tree.body:
        if not isinstance(node, ast.AnnAssign) or not isinstance(node.target, ast.Name):
            continue
        if node.target.id != "TASKS" or not isinstance(node.value, ast.Dict):
            continue
        descriptions = {}
        for key, value in zip(node.value.keys, node.value.values, strict=True):
            if not isinstance(key, ast.Constant) or not isinstance(value, ast.Dict):
                continue
            for field, text in zip(value.keys, value.values, strict=True):
                if isinstance(field, ast.Constant) and field.value == "desc":
                    descriptions[str(key.value)] = ast.literal_eval(text)
        return descriptions
    raise ValueError("В src_oop/tasks_registry.py не найден реестр TASKS")


def read_timer_states() -> dict[str, str]:
    """Читает включённость таймеров systemd, чтобы найти выгрузки, не перенесённые на сервер."""
    try:
        result = subprocess.run(
            ["systemctl", "--user", "list-unit-files", "--type=timer", "--no-legend", "--no-pager"],
            capture_output=True,
            text=True,
            check=True,
            timeout=15,
        )
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
        return {}
    states = {}
    for line in result.stdout.splitlines():
        fields = line.split()
        if len(fields) >= 2:
            states[fields[0]] = fields[1]
    return states


def read_active_timers() -> set[str]:
    """Получает реально загруженные таймеры, отделяя активное расписание от включённых unit-файлов."""
    try:
        result = subprocess.run(
            ["systemctl", "--user", "list-timers", "--all", "--no-legend", "--no-pager"],
            capture_output=True,
            text=True,
            check=True,
            timeout=15,
        )
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
        return set()
    return {
        fields[4]
        for line in result.stdout.splitlines()
        if len(fields := line.split()) >= 5 and fields[4].startswith("start-vector-")
    }


def main() -> None:
    """Выводит все запланированные выгрузки с описанием и состоянием переноса на Linux."""
    config = json.loads(
        (PROJECT_ROOT / "deploy" / "windows_task_scheduler" / "schedule.json").read_text(
            encoding="utf-8"
        )
    )
    descriptions = read_descriptions()
    states = read_timer_states()
    active_timers = read_active_timers()
    print(f"Задач в расписании: {len(config['tasks'])}. Часовой пояс: {config['timezone']}\n")
    for task in config["tasks"]:
        name = task["name"]
        if name in COMPOSITE_TASKS:
            timer_name = "start-vector-market-pipeline.timer"
            candidate_names = (timer_name,)
            is_composite = True
        else:
            candidate_names = TASK_TIMER_ALIASES.get(name, (f"start-vector-{name}.timer",))
            is_composite = False
        active_candidates = set(candidate_names) & active_timers
        enabled_candidates = {states.get(candidate, "нет таймера") for candidate in candidate_names}
        if active_candidates:
            state = "активен"
        elif "enabled" in enabled_candidates:
            state = "включён, но не активен"
        elif any(value != "нет таймера" for value in enabled_candidates):
            state = ", ".join(sorted(enabled_candidates))
        else:
            state = "нет таймера"
        if is_composite and state == "активен":
            state = "активен через market-pipeline"
        print(f"{name} | {state} | {task['schedule']}")
        print(f"  {descriptions.get(name, 'Нет описания в реестре')}")
    extra = set(descriptions) - {task["name"] for task in config["tasks"]}
    if extra:
        print(f"\nВ реестре без расписания: {', '.join(sorted(extra))}")


if __name__ == "__main__":
    main()
