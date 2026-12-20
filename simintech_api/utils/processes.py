"""Работа с процессами SimInTech (mmain.exe).

Надёжное получение PID'ов процессов SimInTech и их завершение. Используется
для очистки процессов, порождённых тестами, не трогая процессы, которые
существовали до начала работы.
"""
from __future__ import annotations

import ntpath
import os
import subprocess
import sys
from typing import Iterable, Optional, Set, Tuple

from . import job_object


def get_mmain_pids() -> Set[int]:
    """Вернуть множество PID всех запущенных процессов mmain.exe.

    Использует несколько методов (wmic, tasklist, PowerShell) и объединяет
    результаты — так надёжнее, чем любой один метод (зависит от локали,
    прав, версии Windows). Вне Windows — пустое множество.

    Вывод команд читается с `errors="replace"`, и это не украшение: под
    `PYTHONUTF8=1` (обязательным для живых прогонов) текстовый режим
    `subprocess` декодирует вывод как UTF-8, а `tasklist`/`wmic` на русской
    консоли пишут в cp866 — поток-читатель падал `UnicodeDecodeError`-ом, и
    фикстура владения процессами срывалась на ровном месте (замер
    01.10.2026: живой прогон упал в setup с PytestUnhandledThreadException).
    PID'ы — цифры, и они переживают любую однобайтовую перекодировку.
    """
    if sys.platform != "win32":
        return set()
    pids: Set[int] = set()
    pids |= _pids_wmic()
    pids |= _pids_tasklist()
    pids |= _pids_powershell()
    return pids


def get_mmain_pids_strict() -> Set[int]:
    """PID mmain.exe, отказывая при отказе всех способов сканирования.

    В отличие от `get_mmain_pids`, пустое множество здесь означает только
    подтверждённый успешный скан без процессов: если ни один из способов
    (wmic, tasklist, PowerShell) не завершился успешно, поднимается
    `RuntimeError`, чтобы проверка владения профилем не приняла сбой
    сканера за отсутствие чужих процессов. Вне Windows: пустое множество.
    """
    if sys.platform != "win32":
        return set()
    scans = (_scan_wmic(), _scan_tasklist(), _scan_powershell())
    successful = [item for item in scans if item is not None]
    if not successful:
        raise RuntimeError(
            "ни один способ проверки процессов mmain.exe не завершился "
            "успешно")
    pids: Set[int] = set()
    for item in successful:
        pids |= item or set()
    return pids


def kill_pids(pids: Iterable[int]) -> None:
    """Принудительно завершить процессы по PID (Windows)."""
    if sys.platform != "win32":
        return
    for pid in pids:
        try:
            subprocess.run(
                ["taskkill", "/F", "/PID", str(pid)],
                capture_output=True, timeout=10,
            )
        except Exception:
            pass


def wait_for_pid_exit(
    pid: int, timeout: float = 5.0, poll_interval: float = 0.1
) -> bool:
    """Ждать исчезновения exact mmain.exe PID.

    Возвращает True, если PID отсутствует среди mmain.exe в пределах timeout.
    Используется перед аварийным fallback kill после COM release.
    """
    if sys.platform != "win32" or pid <= 0:
        return True

    import time

    deadline = time.monotonic() + timeout
    while True:
        if pid not in get_mmain_pids():
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(poll_interval)


#: Допуск сравнения времени создания процесса (FILETIME точнее, но между
#: отдельными чтениями возможна погрешность округления).
_IDENTITY_TIME_TOLERANCE = 0.001


def normalize_executable_path(path: str) -> str:
    """Нормализовать путь исполняемого файла для сравнения идентичности.

    На Windows и для Windows-стиля путей (диск, UNC, обратные слэши)
    применяется `ntpath.normcase`: регистр и разделители не различаются.
    На POSIX обычные пути остаются регистрозависимыми.
    """
    windows_style = (
        path.startswith("\\\\")
        or (len(path) >= 2 and path[1] == ":")
        or "\\" in path
    )
    if sys.platform == "win32" or windows_style:
        return ntpath.normcase(path)
    return os.path.normcase(path)


def identity_matches(
    expected_created_at: Optional[float],
    expected_executable: str,
    created_at: Optional[float],
    executable: str,
) -> bool:
    """Совпадает ли текущая идентичность процесса с ожидаемой.

    PID один не доказывает тот же процесс (он переиспользуется ОС). Если
    ожидаемое время создания известно, а текущее другое или не читается,
    процесс считается чужим. Путь исполняемого файла сравнивается без учёта
    регистра, как на Windows.
    """
    compared = False
    if expected_created_at is not None:
        if created_at is None:
            return False
        if abs(float(expected_created_at) - float(created_at)) > (
                _IDENTITY_TIME_TOLERANCE):
            return False
        compared = True
    if expected_executable:
        if not executable:
            return False
        if normalize_executable_path(
                expected_executable) != normalize_executable_path(executable):
            return False
        compared = True
    return compared


def process_identity(pid: int) -> Optional[Tuple[Optional[float], str]]:
    """Время создания и путь исполняемого файла процесса или None.

    Читается по одному открытому хэндлу процесса; вне Windows или при
    отказе открыть процесс возвращает None.
    """
    if sys.platform != "win32" or pid <= 0:
        return None
    handle, _ = job_object.open_process_handle(
        pid, job_object._PROCESS_QUERY_LIMITED_INFORMATION)
    if not handle:
        return None
    try:
        return job_object.process_identity_handle(handle)
    finally:
        job_object.close_handle(handle)


def process_executable_path(pid: int) -> Optional[str]:
    """Путь к исполняемому файлу процесса по PID или None."""
    info = process_identity(pid)
    if info is None or not info[1]:
        return None
    return info[1]


def owned_process_alive(
    pid: int,
    created_at: Optional[float],
    executable: str,
) -> bool:
    """Жив ли свой процесс с подтверждённой идентичностью.

    Чужой процесс с тем же PID (переиспользование PID) даёт False:
    сначала сверяются время создания и путь исполняемого файла по одному
    хэндлу, затем проверяется код выхода.
    """
    if sys.platform != "win32" or pid <= 0:
        return False
    handle, _ = job_object.open_process_handle(
        pid, job_object._PROCESS_QUERY_LIMITED_INFORMATION)
    if not handle:
        return False
    try:
        info = job_object.process_identity_handle(handle)
        if info is None or not identity_matches(
                created_at, executable, info[0], info[1]):
            return False
        return job_object.is_handle_alive(handle)
    finally:
        job_object.close_handle(handle)


def terminate_owned_process(
    pid: int,
    created_at: Optional[float],
    executable: str,
    *,
    timeout_s: float = 5.0,
    exit_code: int = 1,
) -> bool:
    """Завершить только свой процесс, проверив идентичность по хэндлу.

    Завершение идёт по открытому хэндлу после сверки времени создания и
    пути исполняемого файла, а не по имени `mmain.exe`, одному PID или
    совпадению командной строки. Возвращает True, если процесс подтверждённо
    завершён (включая случай, когда он уже был мёртв при совпавшей
    идентичности).
    """
    if sys.platform != "win32" or pid <= 0:
        return False
    access = (job_object._PROCESS_TERMINATE
              | job_object._PROCESS_QUERY_LIMITED_INFORMATION
              | job_object._SYNCHRONIZE)
    handle, _ = job_object.open_process_handle(pid, access)
    if not handle:
        return False
    try:
        info = job_object.process_identity_handle(handle)
        if info is None or not identity_matches(
                created_at, executable, info[0], info[1]):
            return False
        if not job_object.is_handle_alive(handle):
            return True
        terminated, _ = job_object.terminate_process_handle(handle, exit_code)
        if not terminated:
            return False
        return job_object.wait_for_handle(handle, timeout_s)
    finally:
        job_object.close_handle(handle)

# ─── Внутренние методы ─────────────────────────────────────────────


def _scan_wmic() -> Optional[Set[int]]:
    try:
        completed = subprocess.run(
            ["wmic", "process", "where", "name='mmain.exe'", "get", "ProcessId"],
            capture_output=True, text=True, errors="replace", timeout=10,
        )
    except Exception:
        return None
    if completed.returncode != 0:
        return None
    result: Set[int] = set()
    for line in (completed.stdout or "").splitlines():
        line = line.strip()
        if line.isdigit():
            result.add(int(line))
    return result


def _scan_tasklist() -> Optional[Set[int]]:
    try:
        completed = subprocess.run(
            ["tasklist", "/FI", "IMAGENAME eq mmain.exe",
             "/FO", "CSV", "/NH"],
            capture_output=True, text=True, errors="replace", timeout=10,
        )
    except Exception:
        return None
    if completed.returncode != 0:
        return None
    result: Set[int] = set()
    for line in (completed.stdout or "").splitlines():
        parts = [p.strip().strip('"') for p in line.split(",")]
        if len(parts) >= 2 and parts[1].isdigit():
            result.add(int(parts[1]))
    return result


def _scan_powershell() -> Optional[Set[int]]:
    try:
        completed = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             "Get-Process mmain -ErrorAction SilentlyContinue "
             "| Select-Object -ExpandProperty Id"],
            capture_output=True, text=True, errors="replace", timeout=15,
        )
    except Exception:
        return None
    if completed.returncode != 0:
        return None
    result: Set[int] = set()
    for line in (completed.stdout or "").splitlines():
        line = line.strip()
        if line.isdigit():
            result.add(int(line))
    return result


def _pids_wmic() -> Set[int]:
    return _scan_wmic() or set()


def _pids_tasklist() -> Set[int]:
    return _scan_tasklist() or set()


def _pids_powershell() -> Set[int]:
    return _scan_powershell() or set()
