"""
Services on real threads: lifecycle, errors, and the watchdog that stops them all.
Timings use generous margins so the tests hold on a loaded machine.
"""

import threading
import time

import pytest

from gridlab_service import BaseService, ServiceManager, ServiceStatus


class Counter(BaseService):
    """Counts its cycles; optionally fails in a hook."""

    def __init__(self, name, period_s=0.05, fail_init=False, fail_at_cycle=None):
        super().__init__(name)
        self.run_each(seconds=period_s)
        self.cycles = 0
        self.cleanups = 0
        self._fail_init = fail_init
        self._fail_at_cycle = fail_at_cycle

    def _initialize(self):
        if self._fail_init:
            raise RuntimeError("no device")

    def _run(self):
        self.cycles += 1
        if self.cycles == self._fail_at_cycle:
            raise RuntimeError("device lost")

    def _cleanup(self):
        self.cleanups += 1


@pytest.fixture(autouse=True)
def fresh_registry():
    ServiceManager._services.clear()
    yield
    for service in ServiceManager._services:
        service.request_stop()
        if service._thread is not None:
            service.join()
    ServiceManager._services.clear()


def wait_for(condition, timeout_s=3.0):
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.01)
    return False


def test_a_service_registers_itself():
    service = Counter("a")
    assert ServiceManager._services == [service]
    assert service._status == ServiceStatus.INACTIVE


def test_lifecycle_run_then_stop_on_request():
    service = Counter("a")
    service.initialize()
    assert service._status == ServiceStatus.INITIALIZED
    service.start()
    time.sleep(1.0)
    assert service._status == ServiceStatus.RUNNING
    service.request_stop()
    service.join()

    assert service._status == ServiceStatus.STOPPED
    assert 17 <= service.cycles <= 23       # one cycle every 50 ms
    assert service.cleanups == 1
    assert service.last_error is None


def test_start_needs_initialize_first():
    service = Counter("a")
    with pytest.raises(RuntimeError):
        service.start()


def test_failed_initialization_raises_and_sets_error():
    service = Counter("a", fail_init=True)
    with pytest.raises(RuntimeError, match="no device"):
        service.initialize()
    assert service._status == ServiceStatus.ERROR
    assert str(service.last_error) == "no device"


def test_an_exception_in_run_stops_the_service_after_cleanup():
    service = Counter("a", fail_at_cycle=3)
    service.initialize()
    service.start()
    service.join()

    assert service._status == ServiceStatus.STOPPED_AFTER_ERROR
    assert service.cycles == 3
    assert service.cleanups >= 1
    assert str(service.last_error) == "device lost"


def test_watchdog_stops_every_service_when_one_fails():
    healthy, faulty = Counter("healthy"), Counter("faulty", fail_at_cycle=3)
    for service in (healthy, faulty):
        service.initialize()
        service.start()

    # Returns by itself: the watchdog sees the error (it looks every 5 s) and halts the services.
    watchdog = threading.Thread(target=ServiceManager.run_loop_with_watchdog, args=([healthy, faulty],))
    watchdog.start()
    watchdog.join(timeout=15)

    assert not watchdog.is_alive()
    assert faulty._status == ServiceStatus.STOPPED_AFTER_ERROR
    assert healthy._status == ServiceStatus.STOPPED
    assert healthy.cleanups == 1


def test_watchdog_with_run_false_only_stops_the_services():
    service = Counter("a")
    service.initialize()
    service.start()
    assert wait_for(lambda: service._status == ServiceStatus.RUNNING)

    ServiceManager.run_loop_with_watchdog([service], run=False)

    assert service._status == ServiceStatus.STOPPED
