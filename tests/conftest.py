"""Общие фикстуры pytest.

Граница COM в тестах разделена явно:

* COM-интеграция (маркер ``integration``, фикстуры ``simintech_available``,
  ``client``): требует Windows с зарегистрированным COM-сервером SimInTech
  (``mmain.exe /regserver``). В другом окружении тесты пропускаются. Клиент
  создаётся и проверяет подтверждённое владение (``SessionOwnership.OWNED``),
  а завершается только управляемым ``shutdown()`` этого OWNED PID.
* CLI/headless-интеграция (маркер ``cli``, фикстура
  ``simintech_cli_available``): работает через командную строку без COM и
  никогда не должна запрашивать ``simintech_available``/``client``. Эти
  фикстуры не создают ``COMClient`` и не подключают COM.

Автоматической очистки процессов mmain.exe здесь нет намеренно. Снимок PID
до старта прогона и разность ``after - before`` небезопасны: чужой экземпляр
может появиться уже после старта прогона и получить сигнал. Ни один тест не
завершает процессы по имени, по разности PID или по чужому/неподтверждённому
PID. Предсуществующие и чужие процессы не трогаются никогда.

Явный запуск Windows-интеграции даже без авто-детекта:
    pytest tests/integration -m integration --run-simintech
"""

import os
import sys

import pytest

# `scripts/`: инструменты репозитория (DLP-гейт публичных данных, генератор
# каталога). Тесты проверяют их наравне с пакетом, а в PYTHONPATH их никто не
# кладёт, поэтому путь добавляется здесь, до сбора тест-модулей.
sys.path.insert(
    0,
    os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts"
    ),
)


def pytest_addoption(parser):
    parser.addoption(
        "--run-simintech",
        action="store_true",
        default=False,
        help="принудительно запускать integration-тесты, даже если "
             "авто-детект COM недоступен",
    )


def pytest_configure(config):
    config.addinivalue_line(
        "markers",
        "integration: тесты, требующие реального COM-сервера SimInTech на Windows",
    )
    config.addinivalue_line(
        "markers",
        "cli: интеграционные тесты командной строки (mmain.exe) без COM-фикстур",
    )
    config.addinivalue_line(
        "markers",
        "performance: бенчмарки производительности placer/router",
    )
    # Сплошные проверки по файлам поставки SimInTech: медленные (обход
    # 9p-каталога) и зависят от установленного SimInTech64. Объявление нужно
    # не только «для порядка»: pytest 9 не добавляет необъявленную метку в
    # ключевые слова теста, поэтому `pytest -m distribution` не выбрал бы
    # ничего, а сама метка ругалась бы предупреждением на каждом прогоне.
    config.addinivalue_line(
        "markers",
        "distribution: сплошные проверки по файлам поставки SimInTech"
        " (медленные, нужен её каталог)",
    )


@pytest.fixture(scope="session")
def simintech_available(pytestconfig) -> bool:
    """True, если COM-сервер SimInTech доступен (только COM-маршрут).

    К уже запущенным процессам авто-детект не подключается: подключение к
    чужому GUI подменило бы «текущую страницу». Пробный клиент создаётся
    только на пустом стенде и завершается управляемым ``shutdown()`` лишь
    при подтверждённом владении; неподтверждённый процесс не убивается.
    """
    if pytestconfig.getoption("--run-simintech"):
        return True
    if sys.platform != "win32":
        print("\n[simintech] COM недоступен: платформа != Windows. "
              "Запустите integration-тесты на Windows.", file=sys.stderr)
        return False
    from simintech_api.utils.processes import get_mmain_pids

    existing = set(get_mmain_pids())
    if existing:
        print(f"\n[simintech] COM-авто-детект не подключается к уже "
              f"запущенным mmain.exe (PID {sorted(existing)}). Закройте "
              f"SimInTech или запустите с --run-simintech для явной проверки "
              f"владения.", file=sys.stderr)
        return False
    try:
        from simintech_api import COMClient, SessionOwnership
        client = COMClient(silent_mode=True)
        client.connect()
        if client.ownership is SessionOwnership.OWNED:
            client.shutdown()
            return True
        client.disconnect()
        return False
    except Exception as exc:
        print(f"\n[simintech] COM недоступен: {exc}", file=sys.stderr)
        return False


@pytest.fixture(scope="session")
def simintech_cli_available() -> bool:
    """True, если CLI-маршрут (mmain.exe) доступен на Windows без COM.

    Фикстура только ищет исполняемый файл и ничего не запускает, не создаёт
    COM-клиента и не подключает COM. Для CLI/headless-тестов (маркер ``cli``).
    """
    if sys.platform != "win32":
        print("\n[simintech] CLI-интеграция недоступна: платформа != Windows.",
              file=sys.stderr)
        return False
    try:
        from simintech_api.cli_runner import CLIAdapter
        CLIAdapter()
        return True
    except Exception as exc:
        print(f"\n[simintech] CLI-интеграция недоступна: {exc}",
              file=sys.stderr)
        return False


@pytest.fixture(scope="session")
def mmain_baseline_pids():
    """Пассивный снимок PID mmain.exe на старте прогона (только диагностика).

    Никакого завершения процессов по этому снимку нет: использование разности
    PID опасно, потому что чужой экземпляр может появиться уже после старта
    прогона. Снимок годится только для диагностического отказа (например,
    «клиент назвал своим PID, живший до прогона»), а не для завершения
    процессов.
    """
    if sys.platform != "win32":
        return set()
    from simintech_api.utils.processes import get_mmain_pids
    return set(get_mmain_pids())


class _UnownedSessionError(RuntimeError):
    """COMClient не подтвердил владение процессом своей сессии."""

    def __init__(self, pid, ownership: str):
        self.pid = pid
        self.ownership = ownership
        super().__init__(
            f"COMClient не подтвердил владение PID {pid}: "
            f"ownership={ownership}. Процесс не завершается.")


def _open_owned_com_client(baseline_pids=()):
    """Подключить COMClient и убедиться в подтверждённом владении OWNED PID.

    При чужом (``EXTERNAL``) или неподтверждённом (``UNKNOWN``) процессе
    клиент только отсоединяется; процесс не получает ни kill, ни shutdown.
    Возвращает подключённый клиент с подтверждённым ``OWNED`` именно тогда,
    когда его можно отпустить управляемым ``shutdown()``.
    """
    from simintech_api import COMClient, SessionOwnership

    client = COMClient(silent_mode=True)
    client.connect()
    owned = client.get_process_id()
    ownership = client.ownership
    if ownership is not SessionOwnership.OWNED:
        client.disconnect()
        raise _UnownedSessionError(owned, ownership.value)
    if owned in set(baseline_pids):
        client.disconnect()
        raise _UnownedSessionError(owned, "preexisting")
    return client


@pytest.fixture(scope="session")
def client(simintech_available, mmain_baseline_pids):
    """Подключённый COMClient, который **владеет** своим процессом SimInTech.

    Владение: точный PID, подтверждённый ``SessionOwnership.OWNED``: только
    для такого PID вызывается управляемый ``shutdown()``. Чужой (``EXTERNAL``)
    и неподтверждённый (``UNKNOWN``) процессы не завершаются никогда: фикстура
    отсоединяется и отказывает (skip/fail) без завершения процессов.

    Новые PID по разности снимков не убиваются: чужой ``mmain.exe`` мог
    появиться уже после старта прогона. Снимок ``mmain_baseline_pids`` здесь
    только пассивная диагностика владения.

    Скоуп сессионный: один процесс на прогон, а не по одному на тест.
    """
    if not simintech_available:
        pytest.skip("COM SimInTech недоступен (нужна Windows + mmain.exe /regserver)")
    import time

    from simintech_api.utils.processes import get_mmain_pids

    try:
        owned_client = _open_owned_com_client(mmain_baseline_pids)
    except _UnownedSessionError as exc:
        if exc.ownership in ("external", "preexisting"):
            pytest.skip(
                f"COM-экземпляр не наш (PID {exc.pid}, "
                f"ownership={exc.ownership}): работа подменила бы чужую "
                f"страницу, и процесс чужого клиента не завершается. "
                f"Закройте SimInTech и повторите.")
        pytest.fail(str(exc))

    owned = owned_client.get_process_id()
    try:
        yield owned_client
    finally:
        # Управляемая уборка: COMClient.shutdown() завершает только
        # подтверждённый OWNED PID своей сессии (и мягко, и с проверкой).
        try:
            removed = owned_client.shutdown()
        except Exception as exc:                            # noqa: BLE001
            print(f"[simintech] shutdown своего процесса {owned}: "
                  f"{type(exc).__name__}: {exc}", file=sys.stderr)
        else:
            if not removed:
                print(f"[simintech] свой процесс {owned} завершить не "
                      f"удалось (shutdown вернул False)", file=sys.stderr)
        time.sleep(0.5)
        if owned in set(get_mmain_pids()):
            print(f"[simintech] свой процесс {owned} ещё виден после "
                  f"shutdown; чужой PID не трогаем", file=sys.stderr)
