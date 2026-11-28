"""Включает подготовленные таймеры, чтобы перенести отключённые выгрузки на сервер."""

import argparse
import shutil
import subprocess
from pathlib import Path


def main() -> None:
    """Включает выбранные таймеры, не меняя расписания уже установленных unit-файлов."""
    parser = argparse.ArgumentParser(description="Включить подготовленные таймеры Start Vector")
    parser.add_argument("--source", type=Path, required=True)
    args = parser.parse_args()

    timer_files = sorted(args.source.glob("start-vector-*.timer"))
    if not timer_files:
        raise SystemExit("В каталоге нет подготовленных таймеров; включение остановлено.")
    timer_names = {timer.name for timer in timer_files}
    funnel_aliases = {"start-vector-funnel-sales.timer", "start-vector-funnel_sales.timer"}
    if funnel_aliases <= timer_names:
        raise SystemExit("Найдены два таймера funnel_sales; включение остановлено во избежание дубля.")

    unit_dir = Path.home() / ".config" / "systemd" / "user"
    unit_dir.mkdir(parents=True, exist_ok=True)
    selected_timers = []
    for timer_source in timer_files:
        timer_target = unit_dir / timer_source.name
        if timer_target.exists():
            selected_timers.append(timer_source.name)
        else:
            shutil.copy2(timer_source, timer_target)
            selected_timers.append(timer_source.name)

    subprocess.run(["systemctl", "--user", "daemon-reload"], check=True)
    if selected_timers:
        subprocess.run(
            ["systemctl", "--user", "enable", "--now", *selected_timers],
            check=True,
        )
    print(f"Включено таймеров: {len(selected_timers)}")


if __name__ == "__main__":
    main()
