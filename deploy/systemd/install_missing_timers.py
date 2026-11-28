"""Устанавливает подготовленные таймеры, чтобы перенести недостающие выгрузки на сервер."""

import argparse
import shutil
import subprocess
from pathlib import Path


def main() -> None:
    """Копирует только новые units в пользовательский systemd и включает соответствующие расписания."""
    parser = argparse.ArgumentParser(description="Установить недостающие таймеры Start Vector")
    parser.add_argument("--source", type=Path, required=True)
    args = parser.parse_args()

    timer_files = sorted(args.source.glob("start-vector-*.timer"))
    if not timer_files:
        raise SystemExit("В каталоге нет подготовленных таймеров; установка остановлена.")

    unit_dir = Path.home() / ".config" / "systemd" / "user"
    unit_dir.mkdir(parents=True, exist_ok=True)
    service_source = args.source / "start-vector@.service"
    service_target = unit_dir / service_source.name
    if not service_target.exists():
        shutil.copy2(service_source, service_target)

    installed_timers = []
    for timer_source in timer_files:
        timer_target = unit_dir / timer_source.name
        if timer_target.exists():
            continue
        shutil.copy2(timer_source, timer_target)
        installed_timers.append(timer_source.name)

    subprocess.run(["systemctl", "--user", "daemon-reload"], check=True)
    if installed_timers:
        subprocess.run(
            ["systemctl", "--user", "enable", "--now", *installed_timers],
            check=True,
        )
    print(f"Включено новых таймеров: {len(installed_timers)}")


if __name__ == "__main__":
    main()
