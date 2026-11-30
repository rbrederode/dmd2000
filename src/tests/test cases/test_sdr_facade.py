from concurrent.futures import Future
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from rtlsdr.rtlsdr import LibUSBError

from sdk.models.comms import CommunicationStatus
from sdr.facade import SDR
from sdr.sdr import SDR as BackendSDR
from sdk.util.xbase import XHardwareFailure


class FailingWorker:
    def __init__(self, exc):
        self.exc = exc
        self.running = True
        self.stopped = False

    def is_running(self):
        return self.running

    def call(self, name, *args, **kwargs):
        future = Future()
        future.set_exception(self.exc)
        return future

    def stop(self):
        self.stopped = True
        self.running = False


def make_facade(worker):
    facade = SDR.__new__(SDR)
    facade._bias_t_enabled = False
    facade._worker = worker
    facade.info = {"Serial": "00000001"}
    facade.connected = CommunicationStatus.ESTABLISHED
    return facade


def test_libusb_error_is_reported_as_hardware_failure():
    worker = FailingWorker(LibUSBError(-4, "Could not get gain mode"))
    facade = make_facade(worker)

    with pytest.raises(XHardwareFailure) as err:
        facade._invoke("set_auto_gain")

    assert "SDR device disconnected or unavailable while calling set_auto_gain" in str(err.value)
    assert "Could not get gain mode" in str(err.value)
    assert facade.connected == CommunicationStatus.NOT_ESTABLISHED
    assert facade._worker is None
    assert worker.stopped is True


def test_non_hardware_errors_are_not_wrapped():
    worker = FailingWorker(ValueError("bad caller input"))
    facade = make_facade(worker)

    with pytest.raises(ValueError, match="bad caller input"):
        facade._invoke("set_auto_gain")

    assert facade.connected == CommunicationStatus.NOT_ESTABLISHED
    assert facade._worker is worker
    assert worker.stopped is False


@pytest.mark.parametrize('streaming', [True, False])
def test_scheduled_preparation_reaches_backend_through_public_facade(streaming):
    prepare = Mock()
    backend = BackendSDR.__new__(BackendSDR)
    backend.driver = SimpleNamespace(start_sampling_at=prepare) if streaming else SimpleNamespace()
    class Worker:
        def is_running(self):
            return True
        def call(self, name, *args, **kwargs):
            future = Future()
            future.set_result(getattr(backend, name)(*args, **kwargs))
            return future
    facade = make_facade(Worker())
    facade.start_sampling_at(1796041425.253370)
    if streaming:
        prepare.assert_called_once_with(1796041425.253370)
    else:
        prepare.assert_not_called()


@pytest.mark.parametrize("method", ["stream_reset", "read_samples"])
def test_live_freshness_failures_propagate_and_stop_worker(method):
    worker = FailingWorker(XHardwareFailure("stream freshness failure"))
    facade = make_facade(worker)

    with pytest.raises(XHardwareFailure, match="stream freshness failure"):
        getattr(facade, method)()

    assert worker.stopped
    assert facade._worker is None
    # Cleanup after the fatal error remains idempotent.
    assert facade.stream_reset() == 0
