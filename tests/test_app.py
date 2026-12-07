"""
Tests for the Pi API with a fake serial port standing in for the Arduino firmware.

Run:  pip install -r requirements.txt pytest && python -m pytest
"""
import os
import subprocess
import sys
import threading

import pytest

os.environ.setdefault('CART', 'hat')          # app.py refuses to start without one

import app as pi                               # noqa: E402
import commands                                # noqa: E402


class FakeSerial:
    """
    Minimal pyserial stand-in. `script` maps a command to the lines the firmware answers.
    Lines in `pending` are returned before anything else (e.g. a late DONE).
    """
    is_open = True

    def __init__(self, script=None, pending=None, release=None):
        self.script = script or {}
        self.buffer = list(pending or [])
        self.written = []
        self.release = release      # threading.Event: block readline() until set

    def write(self, data):
        cmd = data.decode().rstrip('\n')
        self.written.append(cmd)
        self.buffer.extend(self.script.get(cmd, [f'ERR: {cmd}']))

    def readline(self):
        if self.release is not None:
            self.release.wait(5)
        return (self.buffer.pop(0) + '\n').encode() if self.buffer else b''

    def reset_input_buffer(self):
        self.buffer.clear()

    def close(self):
        pass


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(pi, '_desynced', False)
    monkeypatch.setattr(pi, '_flush_before_next', False)
    monkeypatch.setattr(pi, '_job', None)
    pi.app.config['TESTING'] = True
    return pi.app.test_client()


def use_serial(monkeypatch, fake):
    monkeypatch.setattr(pi, 'ser', fake)
    return fake


# ----- protocol -----

def test_command_filters_heartbeats(client, monkeypatch):
    use_serial(monkeypatch, FakeSerial({'SXMA,500': ['Calling move x', 'HB,1200,BUSY', 'moving', 'DONE']}))
    body = client.post('/api/command', json={'command': 'SXMA,500'}).get_json()
    assert body['arduino_result'] == 'DONE'
    assert body['arduino_response'] == ['Calling move x', 'moving', 'DONE']
    assert pi._last_heartbeat['arduino_state'] == 'BUSY'


def test_firmware_err_is_still_a_success(client, monkeypatch):
    use_serial(monkeypatch, FakeSerial())
    resp = client.post('/api/command', json={'command': 'NOPE'})
    assert resp.status_code == 200
    assert resp.get_json()['arduino_result'] == 'ERR'


def test_timeout_marks_desync_and_next_command_skips_the_late_done(client, monkeypatch):
    fake = use_serial(monkeypatch, FakeSerial({'SXC': [], 'SXP': ['Position = 5', 'DONE']}))
    resp = client.post('/api/command', json={'command': 'SXC', 'timeout': 0.05})
    assert resp.status_code == 503
    assert resp.get_json()['error'] == 'TIMEOUT_NO_TERMINAL'
    assert pi._desynced

    fake.buffer.append('DONE')      # the late terminal of SXC finally arrives
    body = client.post('/api/command', json={'command': 'SXP'}).get_json()
    assert body['arduino_response'] == ['Position = 5', 'DONE']
    assert not pi._desynced


def test_no_arduino_does_not_crash(client, monkeypatch):
    monkeypatch.setattr(pi, 'ser', None)
    monkeypatch.setattr(pi, '_last_connect_attempt', 0.0)
    monkeypatch.setattr(pi, 'PORT', '/dev/does-not-exist')
    status = client.get('/api/status').get_json()
    assert status['arduino_status'] == 'disconnected'
    assert status['arduino_error'] == 'SERIAL_DISCONNECTED'
    assert client.get('/api/health').status_code == 200


# ----- validation -----

@pytest.mark.parametrize('payload, message', [
    ({'command': ''}, 'Missing command'),
    ({'command': 'SXH\nSYH'}, 'one line'),
    ({'command': 'X' * 65}, 'one line'),
    ({'command': 'SXH', 'timeout': 'soon'}, 'Invalid timeout'),
    ({'command': 'SXH', 'timeout': 0}, 'at most'),
    ({'command': 'SXH', 'timeout': 301}, 'at most'),
])
def test_bad_requests(client, monkeypatch, payload, message):
    fake = use_serial(monkeypatch, FakeSerial())
    resp = client.post('/api/command', json=payload)
    assert resp.status_code == 400
    assert message in resp.get_json()['error']
    assert fake.written == []


def test_missing_body(client):
    assert client.post('/api/command', data='not json', content_type='text/plain').status_code == 400


# ----- one command at a time -----

def test_busy_while_a_command_runs(client, monkeypatch):
    release = threading.Event()
    use_serial(monkeypatch, FakeSerial({'SXC': ['DONE']}, release=release))
    worker = threading.Thread(target=lambda: pi.app.test_client().post('/api/command', json={'command': 'SXC'}))
    worker.start()
    try:
        for _ in range(100):            # wait until the command has claimed the job
            if pi.current_job():
                break
            threading.Event().wait(0.01)

        status = client.get('/api/status').get_json()
        assert status['arduino_status'] == 'busy'
        assert status['running']['command'] == 'SXC'

        second = client.post('/api/command', json={'command': 'SYC'})
        assert second.status_code == 409
        assert second.get_json()['running']['command'] == 'SXC'
        assert client.get('/api/ping').status_code == 409
    finally:
        release.set()
        worker.join(5)
    assert pi.current_job() is None


# ----- discovery -----

def test_status_reports_timeouts_and_version(client, monkeypatch):
    use_serial(monkeypatch, FakeSerial({'?': ['Ceiling Rig Front', 'DONE']}))
    body = client.get('/api/status').get_json()
    assert body['arduino_status'] == 'connected'
    assert body['rig_name'] == 'Ceiling Rig Front'
    assert body['command_timeout'] == pi.COMMAND_TIMEOUT
    assert body['max_command_timeout'] == pi.MAX_COMMAND_TIMEOUT
    assert body['app_version'] == pi.APP_VERSION
    assert body['cart'] == pi.CART


def test_probe_answered_without_done_counts_as_connected(client, monkeypatch):
    # Firmware that answers `?` with its name only: alive, and no late DONE is on its way,
    # so it must not leave the Pi waiting for one (desync) before every later command.
    monkeypatch.setattr(pi, 'PROBE_TIMEOUT', 0.05)
    fake = use_serial(monkeypatch, FakeSerial({'?': ['Camera Lift Rig'], 'SXP': ['Position = 5', 'DONE']}))
    body = client.get('/api/status').get_json()
    assert body['arduino_status'] == 'connected' and body['rig_name'] == 'Camera Lift Rig'
    assert not pi._desynced
    fake.buffer.append('DONE')       # a DONE after all, but too late: must not end the next command
    body = client.post('/api/command', json={'command': 'SXP'}).get_json()
    assert body['arduino_response'] == ['Position = 5', 'DONE']
    assert client.get('/api/ping').get_json()['rig_name'] == 'Camera Lift Rig'


def test_silent_probe_is_disconnected(client, monkeypatch):
    monkeypatch.setattr(pi, 'PROBE_TIMEOUT', 0.05)
    use_serial(monkeypatch, FakeSerial({'?': []}))
    body = client.get('/api/status').get_json()
    assert body['arduino_status'] == 'disconnected'
    assert body['arduino_error'] == 'TIMEOUT_NO_TERMINAL'


def test_a_normal_command_without_done_still_times_out(client, monkeypatch):
    # Only the probe may end without DONE: a move that never answers DONE is a real timeout
    use_serial(monkeypatch, FakeSerial({'SXMA,5': ['moving']}))
    resp = client.post('/api/command', json={'command': 'SXMA,5', 'timeout': 0.05})
    assert resp.status_code == 503 and resp.get_json()['error'] == 'TIMEOUT_NO_TERMINAL'
    assert pi._desynced


def test_command_catalog_has_every_timeout_filled_in(client, monkeypatch):
    monkeypatch.setattr(pi, 'CART', 'hat')
    body = client.get('/api/commands').get_json()
    entries = [a for g in body['groups'] for a in g['actions']]
    entries += [g[kind] for g in body['groups'] for kind in commands.MOVE_KINDS if kind in g]
    assert entries and all(e['timeout'] > 0 for e in entries)
    calibrate = next(a for a in body['groups'][0]['actions'] if a['cmd'] == 'SXC')
    assert calibrate['timeout'] == pi.COMMAND_TIMEOUT
    assert body['home_sequence'] == ['SXH', 'SYH', 'SZH', 'RH']
    assert body['cart'] == 'hat' and body['cart_label'] == 'HAT cart'


def test_cart_picks_the_catalog(client, monkeypatch):
    monkeypatch.setattr(pi, 'CART', 'camera-lift')
    body = client.get('/api/commands').get_json()
    assert body['cart'] == 'camera-lift' and body['cart_label'] == 'Camera lift cart'
    assert [g['title'] for g in body['groups']] == ['Elevator', 'Camera Slider']
    assert client.get('/api/health').get_json()['cart'] == 'camera-lift'


def test_unknown_or_missing_cart_refuses_to_start():
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    for cart, message in (('mega', "CART='mega' is not supported"), ('', "CART='' is not supported")):
        env = {**os.environ, 'CART': cart, 'SERIAL_PORT': 'no-such-port'}
        result = subprocess.run([sys.executable, '-c', 'import app'], env=env, capture_output=True, text=True,
                                cwd=root)
        assert result.returncode != 0 and message in result.stderr


# ----- Arduino restart detection (arduino_session) -----

def test_command_reports_the_arduino_session(client, monkeypatch):
    use_serial(monkeypatch, FakeSerial({'SXH': ['home x', 'DONE']}))
    body = client.post('/api/command', json={'command': 'SXH'}).get_json()
    assert body['arduino_session'] == pi.arduino_session()


def test_heartbeat_going_backwards_starts_a_new_session(client, monkeypatch):
    monkeypatch.setattr(pi, '_last_heartbeat', {'millis': 50000, 'arduino_state': 'IDLE', 'received_at': 0})
    use_serial(monkeypatch, FakeSerial({'SXP': ['HB,1200,IDLE', '0', 'DONE']}))
    before = pi.arduino_session()
    body = client.post('/api/command', json={'command': 'SXP'}).get_json()
    assert body['arduino_session'] != before


def test_opening_the_serial_port_starts_a_new_session(monkeypatch):
    class Port(FakeSerial):
        def __init__(self, *args, **kwargs):
            super().__init__()
    monkeypatch.setattr(pi, 'ser', None)
    monkeypatch.setattr(pi, '_last_connect_attempt', 0.0)
    monkeypatch.setattr(pi.serial, 'Serial', Port)
    monkeypatch.setattr(pi.time, 'sleep', lambda s: None)
    Port.reset_input_buffer = lambda self: None
    before = pi.arduino_session()
    assert pi.open_serial()
    assert pi.arduino_session() != before


def test_compose_file_is_valid_yaml_with_string_environment():
    # A ": " inside "- CART=${CART:?...: ...}" turned that item into a mapping and docker compose
    # refused the whole file: every environment entry must stay a plain "NAME=value" string.
    yaml = pytest.importorskip('yaml')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    compose = yaml.safe_load(open(os.path.join(root, 'docker-compose.yml'), encoding='utf-8'))
    env = compose['services']['arduino-controller']['environment']
    assert all(isinstance(e, str) and '=' in e for e in env), env
    assert any(e.startswith('CART=${CART:?') for e in env)
