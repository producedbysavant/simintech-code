"""Исключения headless-ядра SimInTech.

Иерархия совместима с именами прежнего CLI-движка MCP: `CliError` и его
подклассы сохраняют смысл и дополнительные атрибуты (`stdout`, `stderr`,
`command` у тайм-аута). Все ошибки наследуют чистый `SimInTechError` и не
тянут COM, FastMCP или внутренности `simintech_api.core`.
"""

from __future__ import annotations

from typing import (
    TYPE_CHECKING,
    Any,
    Dict,
    Mapping,
    Optional,
    Sequence,
    Tuple,
)

if TYPE_CHECKING:
    from .protocol import CleanupStatus

from simintech_api.exceptions import SimInTechError


class HeadlessError(SimInTechError):
    """Базовая ошибка headless-слоя (без COM и FastMCP)."""


class CliError(HeadlessError):
    """Ошибка запуска или проверки командной строки mmain.exe."""


class CliValidationError(CliError, ValueError):
    """Аргумент, имя или путь небезопасны для командной строки mmain.exe."""


class MmainNotFoundError(CliError, FileNotFoundError):
    """Исполняемый файл mmain.exe не найден."""


class CliTimeoutError(CliError, TimeoutError):
    """mmain.exe не завершился за отведённое время."""

    def __init__(self, message: str, *, stdout: str = "", stderr: str = "",
                 command: Sequence[str] = (),
                 outcome: Any = None, opid: str = "",
                 cleanup_status: str = "") -> None:
        self.stdout = stdout
        self.stderr = stderr
        self.command = tuple(command)
        self.outcome = outcome
        self.opid = opid
        self.cleanup_status = cleanup_status
        super().__init__(message)


class CliArtifactError(CliError):
    """Ожидаемый артефакт или маркер не создан либо не прошёл проверку."""


class ProcessLaunchError(HeadlessError):
    """Не удалось подготовить или запустить собственный процесс."""


class ProfileBusyError(HeadlessError):
    """Профиль SimInTech занят другим владельцем.

    Хранит сведения о держателе из файла владельца и соседнего state json:
    PID, вид владельца, opid и время захвата. Отсутствие сведений не отменяет
    отказ: чужой процесс при этом не трогается.
    """

    def __init__(
        self,
        message: str = "",
        *,
        holder_pid: Optional[int] = None,
        holder_kind: Optional[str] = None,
        holder_opid: Optional[str] = None,
        holder_acquired_at: Optional[float] = None,
        mutex_name: str = "",
        details: Optional[Mapping[str, Any]] = None,
    ) -> None:
        self.holder_pid = holder_pid
        self.holder_kind = holder_kind
        self.holder_opid = holder_opid
        self.holder_acquired_at = holder_acquired_at
        self.mutex_name = mutex_name
        self.details: Dict[str, Any] = dict(details or {})
        if not message:
            where = (f" (PID держателя {holder_pid})"
                     if holder_pid is not None
                     else " (PID держателя неизвестен)")
            kind = f", владелец {holder_kind}" if holder_kind else ""
            opid = f", opid {holder_opid}" if holder_opid else ""
            name = f" «{mutex_name}»" if mutex_name else ""
            message = (
                f"Профиль SimInTech занят другим клиентом{where}: "
                f"замок{name} удерживается{kind}{opid}. "
                f"Дождитесь завершения того клиента; чужой процесс не тронут."
            )
        super().__init__(message)


class OwnershipUnknownError(HeadlessError):
    """Владение профилем или замком не удалось подтвердить.

    Например, попытка освободить замок из чужого потока: Windows отпускает
    мьютекс только из потока-владельца, поэтому замок и файлы владельца
    остаются на месте, а состояние не называется «сброшенным».
    """


class CleanupError(HeadlessError):
    """Очистка процесса, профиля или временных данных не подтверждена.

    Для ошибки, поднятой после запуска процесса, несут статус очистки и
    признак запуска: исполнитель обязан сохранить `unknown`/`incomplete`,
    не отпускать аренду профиля и записать блокирующий итог в журнал.
    """

    def __init__(
        self,
        message: str = "",
        *,
        cleanup_status: Optional["CleanupStatus"] = None,
        cleanup_error: str = "",
        process_started: bool = True,
    ) -> None:
        super().__init__(message)
        self.cleanup_status = cleanup_status
        self.cleanup_error = cleanup_error or message
        self.process_started = bool(process_started)


def cleanup_failure_info(
    exc: BaseException,
) -> Optional[Tuple["CleanupStatus", str]]:
    """Достать статус недоказанной очистки из исключения исполнителя.

    Явный контракт: `CleanupError` всегда означает недоказанную очистку
    (по умолчанию `unknown`), а исключение после запуска процесса несёт
    атрибуты `cleanup_status`, `cleanup_error` и `process_started`.
    """
    from .protocol import CleanupStatus

    if isinstance(exc, CleanupError):
        status: Optional[CleanupStatus] = exc.cleanup_status
        if status is None:
            status = CleanupStatus.UNKNOWN
        return status, exc.cleanup_error or str(exc)
    raw = getattr(exc, "cleanup_status", None)
    if not getattr(exc, "process_started", False):
        return None
    status = raw if isinstance(raw, CleanupStatus) else None
    if status is None and isinstance(raw, str):
        try:
            status = CleanupStatus(raw)
        except ValueError:
            status = None
    if status is None:
        return None
    error = str(getattr(exc, "cleanup_error", "") or str(exc))
    return status, error


class JournalError(HeadlessError):
    """Ошибка журнала операций (запись намерения или итога)."""


class ReconciliationRequiredError(HeadlessError):
    """Перед новой записью требуется сверка прежнего результата.

    Возникает, когда предыдущая операция оставила статус `partial`,
    `unknown`, недоказанную очистку или опубликованный результат с неудачной
    очисткой.
    """

    def __init__(self, message: str = "", *, opid: Optional[str] = None,
                 reason: str = "") -> None:
        self.opid = opid
        self.reason = reason
        super().__init__(message or reason)
