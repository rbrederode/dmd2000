from types import SimpleNamespace
from datetime import datetime, timezone
import socket

import pytest

from dsh.drivers.md01.md01_driver import MD01Driver
from dsh.drivers.md01.md01_msg import MD01Msg
from sdk.util.xbase import XTimeoutWaitingForResponse
from sdk.util.xbase import XInvalidTransition
from sdk.models.dsh import DishModel


MD01_RESPONSE = bytes.fromhex("57030600000a030600000a20")


class FakeSocket:
    def __init__(self, response_chunks):
        self.response_chunks = list(response_chunks)
        self.connected_to = None
        self.sent = None
        self.recv_sizes = []
        self.closed = False

    def settimeout(self, timeout):
        self.timeout = timeout

    def connect(self, address):
        self.connected_to = address

    def sendall(self, data):
        self.sent = data

    def recv(self, size):
        self.recv_sizes.append(size)
        if not self.response_chunks:
            return b""

        chunk = self.response_chunks.pop(0)
        result = chunk[:size]
        remainder = chunk[size:]
        if remainder:
            self.response_chunks.insert(0, remainder)
        return result

    def close(self):
        self.closed = True


class RecordingTrace:
    def __init__(self):
        self.messages = []

    def log_message(self, direction, message, interface):
        self.messages.append((direction, message, interface, bytes(message.msg_data)))


def make_driver():
    driver = MD01Driver.__new__(MD01Driver)
    driver.md01_config = SimpleNamespace(
        host="192.0.2.1",
        port=23,
        offset_alt=0.0,
        offset_az=0.0,
        min_alt=0.0,
        max_alt=90.0,
        min_az=-180.0,
        max_az=540.0,
    )
    driver.dsh_model = SimpleNamespace(dsh_id="dish001")
    driver.trace = None
    driver.last_command_time = 0
    driver._last_set_command_data = None
    driver._rate_limit_wait = lambda command: None
    return driver


def test_last_successful_communication_records_only_valid_responses(monkeypatch):
    sockets = iter([FakeSocket([MD01_RESPONSE]), FakeSocket([b'bad']), FakeSocket([b'bad'])])
    monkeypatch.setattr('dsh.drivers.md01.md01_driver.socket.socket', lambda *args, **kwargs: next(sockets))
    driver = make_driver()
    driver.dsh_model = DishModel(dsh_id='dish001')
    assert driver.dsh_model.last_comms_success_dt is None
    command = MD01Msg()
    command.set_cmd(MD01Msg.CMD_STATUS)
    before = datetime.now(timezone.utc)
    driver._send_md01_command(command)
    successful_at = driver.dsh_model.last_comms_success_dt
    assert before <= successful_at <= datetime.now(timezone.utc)
    assert successful_at.tzinfo is timezone.utc
    with pytest.raises(XTimeoutWaitingForResponse):
        driver._send_md01_command(command)
    assert driver.dsh_model.last_comms_success_dt == successful_at
    assert DishModel.from_dict(driver.dsh_model.to_dict()).last_comms_success_dt == successful_at
    old_snapshot = driver.dsh_model.to_dict()
    del old_snapshot['last_comms_success_dt']
    assert DishModel.from_dict(old_snapshot).last_comms_success_dt is None


def test_motion_network_response_records_last_communication(monkeypatch):
    from dsh.drivers.motion.motion_driver import MotionDriver
    from sdk.ipc.message import APIMessage

    reply = APIMessage(api_version='1.0')
    reply.set_json_api_header(api_version='1.0', dt=datetime.now(timezone.utc),
        from_system='imu', to_system='app', api_call={
            'msg_type': 'rsp', 'action_code': 'get', 'property': 'imu_data',
            'status': 'success', 'value': {}})
    fake_socket = FakeSocket([reply.to_data()])
    fake_socket.send = fake_socket.sendall
    monkeypatch.setattr('dsh.drivers.motion.motion_driver.socket.socket', lambda *args, **kwargs: fake_socket)
    driver = MotionDriver.__new__(MotionDriver)
    driver.dsh_model = DishModel(dsh_id='dish004')
    driver.motion_config = SimpleNamespace(imu_host='192.0.2.4', imu_port=52500)
    driver._rate_limit_wait = lambda request: None
    before = datetime.now(timezone.utc)
    driver._send_imu_request(reply)
    successful_at = driver.dsh_model.last_comms_success_dt
    assert before <= successful_at <= datetime.now(timezone.utc)
    with pytest.raises(XTimeoutWaitingForResponse):
        driver._send_imu_request(reply)
    assert driver.dsh_model.last_comms_success_dt == successful_at


def test_set_command_consumes_position_response(monkeypatch):
    fake_socket = FakeSocket([MD01_RESPONSE])
    monkeypatch.setattr(
        "dsh.drivers.md01.md01_driver.socket.socket",
        lambda *args, **kwargs: fake_socket,
    )

    command = MD01Msg()
    command.set_position(80.0, 10.0)
    command.set_cmd(MD01Msg.CMD_SET)

    response = make_driver()._send_md01_command(command)

    assert response.alt == 0.0
    assert response.az == 0.0
    assert fake_socket.sent == command.to_data()
    assert fake_socket.recv_sizes == [12]
    assert fake_socket.closed


def test_md01_traces_command_after_send_and_decoded_response(monkeypatch):
    fake_socket = FakeSocket([MD01_RESPONSE])
    monkeypatch.setattr(
        "dsh.drivers.md01.md01_driver.socket.socket",
        lambda *args, **kwargs: fake_socket,
    )
    driver = make_driver()
    driver.trace = RecordingTrace()
    command = MD01Msg()
    command.set_cmd(MD01Msg.CMD_STATUS)

    with monkeypatch.context() as patch:
        original_to_data = command.to_data
        call_count = 0

        def counted_to_data():
            nonlocal call_count
            call_count += 1
            return original_to_data()

        patch.setattr(command, "to_data", counted_to_data)
        response = driver._send_md01_command(command)

    assert call_count == 1
    assert [(entry[0], entry[1]) for entry in driver.trace.messages] == [
        ("TX", command),
        ("RX", response),
    ]
    assert driver.trace.messages[0][3] == fake_socket.sent
    assert driver.trace.messages[1][3] == MD01_RESPONSE
    assert all(
        entry[2] == "MD01 dish001 (192.0.2.1:23)"
        for entry in driver.trace.messages
    )


def test_md01_response_can_arrive_in_multiple_tcp_reads(monkeypatch):
    fake_socket = FakeSocket([MD01_RESPONSE[:5], MD01_RESPONSE[5:]])
    monkeypatch.setattr(
        "dsh.drivers.md01.md01_driver.socket.socket",
        lambda *args, **kwargs: fake_socket,
    )

    command = MD01Msg()
    command.set_cmd(MD01Msg.CMD_STATUS)

    response = make_driver()._send_md01_command(command)

    assert response.alt == 0.0
    assert response.az == 0.0
    assert fake_socket.recv_sizes == [12, 7]
    assert fake_socket.closed


def test_md01_response_discards_adapter_command_prefix(monkeypatch, caplog):
    fake_socket = FakeSocket([b"AT+ENTM\r" + MD01_RESPONSE])
    monkeypatch.setattr(
        "dsh.drivers.md01.md01_driver.socket.socket",
        lambda *args, **kwargs: fake_socket,
    )

    command = MD01Msg()
    command.set_cmd(MD01Msg.CMD_STATUS)

    response = make_driver()._send_md01_command(command)

    assert response.alt == 0.0
    assert response.az == 0.0
    assert fake_socket.recv_sizes == [12, 8]
    assert "discarded 8 unexpected byte(s)" in caplog.text
    assert "AT+ENTM" in caplog.text
    assert fake_socket.closed


def test_md01_response_resynchronizes_across_fragmented_adapter_data(monkeypatch):
    fake_socket = FakeSocket(
        [b"AT+", b"ENTM\rAT+ENTM\r", MD01_RESPONSE[:4], MD01_RESPONSE[4:]]
    )
    monkeypatch.setattr(
        "dsh.drivers.md01.md01_driver.socket.socket",
        lambda *args, **kwargs: fake_socket,
    )

    command = MD01Msg()
    command.set_cmd(MD01Msg.CMD_STATUS)

    response = make_driver()._send_md01_command(command)

    assert response.alt == 0.0
    assert response.az == 0.0
    assert fake_socket.closed


def test_md01_response_reports_adapter_data_without_valid_frame(monkeypatch):
    fake_sockets = [FakeSocket([b"AT+ENTM\r"]), FakeSocket([b"AT+ENTM\r"])]
    sockets = iter(fake_sockets)
    monkeypatch.setattr(
        "dsh.drivers.md01.md01_driver.socket.socket",
        lambda *args, **kwargs: next(sockets),
    )

    command = MD01Msg()
    command.set_cmd(MD01Msg.CMD_STATUS)

    with pytest.raises(
        XTimeoutWaitingForResponse, match="did not receive a valid"
    ) as exc_info:
        make_driver()._send_md01_command(command)

    assert "AT+ENTM" in str(exc_info.value)
    assert all(fake_socket.closed for fake_socket in fake_sockets)


def test_md01_socket_timeout_is_reported_as_domain_timeout(monkeypatch):
    fake_socket = FakeSocket([])

    def raise_timeout(size):
        fake_socket.recv_sizes.append(size)
        raise socket.timeout("timed out")

    fake_socket.recv = raise_timeout
    monkeypatch.setattr(
        "dsh.drivers.md01.md01_driver.socket.socket",
        lambda *args, **kwargs: fake_socket,
    )

    command = MD01Msg()
    command.set_cmd(MD01Msg.CMD_STOP)

    with pytest.raises(
        XTimeoutWaitingForResponse, match="timed-out waiting for rsp"
    ) as exc_info:
        make_driver()._send_md01_command(command)

    assert isinstance(exc_info.value.__cause__, socket.timeout)
    assert fake_socket.closed


def test_md01_command_retries_once_after_response_timeout(monkeypatch, caplog):
    timed_out_socket = FakeSocket([])

    def raise_timeout(size):
        timed_out_socket.recv_sizes.append(size)
        raise socket.timeout("timed out")

    timed_out_socket.recv = raise_timeout
    successful_socket = FakeSocket([MD01_RESPONSE])
    sockets = iter([timed_out_socket, successful_socket])
    monkeypatch.setattr(
        "dsh.drivers.md01.md01_driver.socket.socket",
        lambda *args, **kwargs: next(sockets),
    )

    command = MD01Msg()
    command.set_cmd(MD01Msg.CMD_STATUS)

    response = make_driver()._send_md01_command(command)

    assert response.alt == 0.0
    assert response.az == 0.0
    assert timed_out_socket.closed
    assert successful_socket.closed
    assert "retrying" in caplog.text


def test_md01_suppresses_duplicate_quantised_set_commands():
    driver = make_driver()
    driver.md01_config.offset_alt = 0.0
    driver.md01_config.offset_az = 0.0
    driver.md01_config.min_alt = 0.0
    driver.md01_config.max_alt = 90.0
    sent_commands = []

    def send(command):
        sent_commands.append(command.to_data())
        return MD01Msg()

    driver._send_md01_command = send

    driver._set_md01_altaz(40.927, 212.707)
    driver._set_md01_altaz(40.923, 212.718)
    driver._set_md01_altaz(40.923, 212.818)

    assert len(sent_commands) == 2
    assert sent_commands[0] != sent_commands[1]


def test_md01_set_command_is_clamped_to_configured_azimuth_limits():
    driver = make_driver()
    driver.md01_config.min_az = 0.0
    driver.md01_config.max_az = 360.0
    sent_positions = []

    def send(command):
        sent_positions.append((command.alt, command.az))
        return MD01Msg()

    driver._send_md01_command = send

    driver._set_md01_altaz(40.0, -1.0)
    driver._set_md01_altaz(40.0, 361.0)

    assert sent_positions == [(40.0, 0.0), (40.0, 360.0)]


def test_md01_stop_allows_same_set_command_to_be_sent_again():
    driver = make_driver()
    driver.md01_config.offset_alt = 0.0
    driver.md01_config.offset_az = 0.0
    driver.md01_config.min_alt = 0.0
    driver.md01_config.max_alt = 90.0
    sent_commands = []

    def send(command):
        sent_commands.append(command.to_data())
        return MD01Msg()

    driver._send_md01_command = send

    driver._set_md01_altaz(40.9, 212.7)
    driver._stop_md01()
    driver._set_md01_altaz(40.9, 212.7)

    assert [packet[-2:-1] for packet in sent_commands] == [
        MD01Msg.CMD_SET,
        MD01Msg.CMD_STOP,
        MD01Msg.CMD_SET,
    ]


def tracking_driver(monkeypatch, responses):
    driver = make_driver()
    driver.md01_config.short_way = False
    driver.dsh_model.target = SimpleNamespace(id='Sun')
    driver.dsh_model.pointing_altaz = {'alt': 40., 'az': 200.}
    clock, events = [0.], []
    def wait(command):
        clock[0] += 1.
        events.append('wait')
    def calculate(target):
        events.append('calculate')
        return SimpleNamespace(alt=SimpleNamespace(degree=40.+.2*clock[0]),
                               az=SimpleNamespace(degree=200.+.2*clock[0]))
    driver._rate_limit_wait = wait
    driver.get_desired_altaz = calculate
    sockets = [FakeSocket(chunks) for chunks in responses]
    available = iter(sockets)
    monkeypatch.setattr('dsh.drivers.md01.md01_driver.socket.socket', lambda *a, **k: next(available))
    monkeypatch.setattr('dsh.drivers.md01.md01_driver.time.sleep', lambda _: None)
    return driver, clock, events, sockets


def set_packet(alt, az):
    message = MD01Msg()
    message.set_cmd(MD01Msg.CMD_SET)
    message.set_position(alt, az)
    return message.to_data()


@pytest.mark.parametrize('operation', ['_track', '_scan'])
def test_moving_target_is_recalculated_after_rate_limit(monkeypatch, operation):
    driver, _, events, sockets = tracking_driver(monkeypatch, [[MD01_RESPONSE]])
    getattr(driver, operation)(40., 200.)
    assert events == ['wait', 'calculate']
    assert sockets[0].sent == set_packet(40.2, 200.2)
    assert driver.dsh_model.desired_altaz == {'alt': 40.2, 'az': 200.2}
    assert driver._last_set_command_data == sockets[0].sent


def test_tracking_retry_recalculates_again_after_its_wait(monkeypatch):
    driver, _, events, sockets = tracking_driver(monkeypatch, [[], [MD01_RESPONSE]])
    driver._track(40., 200.)
    assert events == ['wait', 'calculate', 'wait', 'calculate']
    assert sockets[0].sent == set_packet(40.2, 200.2)
    assert sockets[1].sent == set_packet(40.4, 200.4)
    assert driver.dsh_model.desired_altaz == {'alt': 40.4, 'az': 200.4}
    assert driver._last_set_command_data == sockets[1].sent


def test_tracking_refresh_is_not_skipped_when_initial_position_was_duplicate(monkeypatch):
    driver, _, events, sockets = tracking_driver(monkeypatch, [[MD01_RESPONSE]])
    driver._last_set_command_data = set_packet(40., 200.)
    driver._track(40., 200.)
    assert events == ['wait', 'calculate']
    assert sockets[0].sent == set_packet(40.2, 200.2)


def test_duplicate_fresh_position_does_not_open_socket(monkeypatch):
    driver, _, events, sockets = tracking_driver(monkeypatch, [])
    driver._last_set_command_data = set_packet(40.2, 200.2)
    driver._track(40., 200.)
    assert events == ['wait', 'calculate']
    assert not sockets


def test_refreshed_tracking_position_still_checks_limits(monkeypatch):
    driver, _, _, sockets = tracking_driver(monkeypatch, [])
    driver.get_desired_altaz = lambda _: SimpleNamespace(
        alt=SimpleNamespace(degree=91.), az=SimpleNamespace(degree=200.))
    with pytest.raises(XInvalidTransition, match='outside dish limits'):
        driver._track(40., 200.)
    assert not sockets
    assert driver._last_set_command_data is None


def test_slew_keeps_fixed_destination_despite_target_and_wait(monkeypatch):
    driver, _, events, sockets = tracking_driver(monkeypatch, [[MD01_RESPONSE]])
    driver._slew(40., 200.)
    assert events == ['wait']
    assert sockets[0].sent == set_packet(40., 200.)


def test_refresh_short_way_selection_does_not_issue_another_status(monkeypatch):
    driver, _, events, sockets = tracking_driver(monkeypatch, [[MD01_RESPONSE]])
    driver.md01_config.short_way = True
    driver.md01_config.max_alt = 180.
    status_reads = []
    driver._get_md01_altaz = lambda: status_reads.append(True) or (40., 200.)
    driver._track(40., 200.)
    assert len(status_reads) == 1  # Initial selection only; refresh uses cached feedback.
    assert events == ['wait', 'calculate']
    assert sockets[0].sent == set_packet(40.2, 200.2)
