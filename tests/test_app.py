"""
Tests for the Pi API with a fake serial port standing in for the Arduino firmware.

Run:  pip install -r requirements.txt pytest && python -m pytest
"""
import os
import re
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
    Lines in `pending` are returned before anything else (e.g. a late OK).
    """
    is_open = True
    timeout = 1

    def __init__(self, script=None, pending=None, release=None):
        self.script = script or {}
        self.buffer = list(pending or [])
        self.written = []
        self.release = release      # threading.Event: block readline() until set

    def write(self, data):
        cmd = data.decode().rstrip('\n')
        self.written.append(cmd)
        self.buffer.extend(self.script.get(cmd, ['ERROR']))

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
    use_serial(monkeypatch, FakeSerial({'SXMA,500': ['Calling move x', 'HB,1200,BUSY', 'moving', 'OK']}))
    body = client.post('/api/command', json={'command': 'SXMA,500'}).get_json()
    assert body['arduino_result'] == 'OK'
    assert body['arduino_response'] == ['Calling move x', 'moving', 'OK']
    assert pi._last_heartbeat['arduino_state'] == 'BUSY'


def test_firmware_error_is_still_a_success(client, monkeypatch):
    """ERROR = the command was not done; the link itself is fine, so 200 (not 503)."""
    use_serial(monkeypatch, FakeSerial())
    resp = client.post('/api/command', json={'command': 'NOPE'})
    assert resp.status_code == 200
    assert resp.get_json()['arduino_result'] == 'ERROR'
    assert resp.get_json()['arduino_response'] == ['ERROR']


@pytest.mark.parametrize('answer', [['Range must be between 82cm to 182cm'],
                                    ['Range must be between 82cm to 182cm', 'ERROR']])
def test_elevator_range_message_ends_the_command(client, monkeypatch, answer):
    """The elevator refuses 82 – 182 cm with one line; an ERROR right after is read with it."""
    monkeypatch.setattr(pi, 'REJECTION_GRACE', 0.01)
    fake = use_serial(monkeypatch, FakeSerial({'ESP,200': answer, 'EGP': ['120', 'OK']}))
    body = client.post('/api/command', json={'command': 'ESP,200'}).get_json()
    assert (body['arduino_result'], body['arduino_response']) == ('ERROR', answer)
    assert fake.buffer == []                                     # nothing left for the next command
    assert client.post('/api/command', json={'command': 'EGP'}).get_json()['arduino_response'] == ['120', 'OK']


class PromptSerial(FakeSerial):
    """
    A byte stream like the real port: after every answer the firmware prints a `>> ` prompt
    (`prompt`), with no newline after it, so it is read in front of the next answer's first line.
    """

    def __init__(self, script, prompt):
        super().__init__(script)
        self.prompt = prompt
        self.stream = ''

    def write(self, data):
        cmd = data.decode().rstrip('\n')
        self.written.append(cmd)
        self.stream += ''.join(line + '\r\n' for line in self.script.get(cmd, ['ERROR'])) + self.prompt

    def readline(self):
        head, newline, rest = self.stream.partition('\n')   # no newline: what came before the timeout
        self.stream = rest
        return (head + newline).encode()

    def reset_input_buffer(self):
        self.stream = ''


@pytest.mark.parametrize('prompt', ['>> ', '>>\r\n'])
def test_the_prompt_after_each_result_is_not_part_of_the_next_answer(client, monkeypatch, prompt):
    """
    Without this, an answer of only OK reads as '>> OK' and the command waits until its timeout.
    A query (SXP) answers its number, then OK, then the prompt.
    """
    monkeypatch.setattr(pi, 'REJECTION_GRACE', 0.01)
    use_serial(monkeypatch, PromptSerial({'SXH': ['OK'], 'SXP': ['12', 'OK'],
                                          'ESP,200': ['Range must be between 82cm to 182cm']}, prompt))
    answers = [client.post('/api/command', json={'command': cmd, 'timeout': 1}).get_json()
               for cmd in ('SXH', 'SXH', 'ESP,200', 'SXP')]
    assert [(a['arduino_result'], a['arduino_response']) for a in answers] == [
        ('OK', ['OK']), ('OK', ['OK']),
        ('ERROR', ['Range must be between 82cm to 182cm']), ('OK', ['12', 'OK'])]


def test_timeout_marks_desync_and_next_command_skips_the_late_ok(client, monkeypatch):
    fake = use_serial(monkeypatch, FakeSerial({'SXC': [], 'SXP': ['Position = 5', 'OK']}))
    resp = client.post('/api/command', json={'command': 'SXC', 'timeout': 0.05})
    assert resp.status_code == 503
    assert resp.get_json()['error'] == 'TIMEOUT_NO_TERMINAL'
    assert pi._desynced

    fake.buffer.append('OK')        # the late result of SXC finally arrives
    body = client.post('/api/command', json={'command': 'SXP'}).get_json()
    assert body['arduino_response'] == ['Position = 5', 'OK']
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


# ----- command log (GET /api/log) -----

@pytest.fixture
def empty_log(monkeypatch):
    monkeypatch.setattr(pi, '_log', pi.collections.deque(maxlen=pi.LOG_SIZE))


def test_log_keeps_every_command_with_its_answer_newest_first(client, monkeypatch, empty_log):
    use_serial(monkeypatch, FakeSerial({'?': ['HAT rig', 'OK'], 'SXH': ['home x', 'OK']}))
    client.post('/api/command', json={'command': 'SXH'})
    client.post('/api/command', json={'command': 'NOPE'})
    client.get('/api/status')                                    # probes are not logged
    log = client.get('/api/log').get_json()['log']
    assert [(e['command'], e['result'], e['lines']) for e in log] == [
        ('NOPE', 'ERROR', ['ERROR']), ('SXH', 'OK', ['home x', 'OK'])]
    assert log[0]['id'] > log[1]['id'] and not log[0]['running'] and log[0]['seconds'] >= 0


def test_log_shows_a_running_command_and_its_lines_so_far(client, monkeypatch, empty_log):
    release = threading.Event()

    class Slow(FakeSerial):
        def readline(self):
            if self.buffer == ['OK']:
                release.wait(5)                                  # hold the result back
            return super().readline()

    use_serial(monkeypatch, Slow({'SXC': ['calibrating', 'OK']}))
    worker = threading.Thread(target=lambda: pi.app.test_client().post('/api/command', json={'command': 'SXC'}))
    worker.start()
    try:
        for _ in range(200):
            log = client.get('/api/log').get_json()
            if log['log'] and log['log'][0]['lines']:
                break
            threading.Event().wait(0.01)
        entry = log['log'][0]
        assert entry['running'] and entry['result'] is None and entry['lines'] == ['calibrating']
        assert log['running']['command'] == 'SXC'
    finally:
        release.set()
        worker.join(5)
    entry = client.get('/api/log').get_json()['log'][0]
    assert (entry['running'], entry['result'], entry['lines']) == (False, 'OK', ['calibrating', 'OK'])


def test_log_shows_a_test_with_the_arduinos_answer(client, monkeypatch, empty_log):
    """Test (/api/ping) is something a person did, so it is listed; the 5 s status probes are not."""
    use_serial(monkeypatch, FakeSerial({'?': ['HAT rig', 'OK']}))
    client.get('/api/status')
    assert client.post('/api/ping').get_json()['rig_name'] == 'HAT rig'
    log = client.get('/api/log').get_json()['log']
    assert [(e['command'], e['result'], e['lines']) for e in log] == [('?', 'OK', ['HAT rig', 'OK'])]


def test_log_shows_a_test_that_got_no_answer(client, monkeypatch, empty_log):
    use_serial(monkeypatch, None)
    monkeypatch.setattr(pi, '_last_connect_attempt', pi.time.monotonic())   # no reconnect attempt
    assert client.post('/api/ping').status_code == 503
    entry = client.get('/api/log').get_json()['log'][0]
    assert (entry['command'], entry['result'], entry['error']) == ('?', None, 'SERIAL_DISCONNECTED')


def test_log_records_why_nothing_came_back(client, monkeypatch, empty_log):
    use_serial(monkeypatch, FakeSerial({'SXC': ['moving']}))
    client.post('/api/command', json={'command': 'SXC', 'timeout': 0.05})
    entry = client.get('/api/log').get_json()['log'][0]
    assert (entry['result'], entry['error'], entry['lines']) == (None, 'TIMEOUT_NO_TERMINAL', ['moving'])


def test_log_keeps_the_last_entries_only(client, monkeypatch, empty_log):
    monkeypatch.setattr(pi, '_log', pi.collections.deque(maxlen=3))
    use_serial(monkeypatch, FakeSerial({f'C{i}': ['OK'] for i in range(5)}))
    for i in range(5):
        client.post('/api/command', json={'command': f'C{i}'})
    assert [e['command'] for e in client.get('/api/log').get_json()['log']] == ['C4', 'C3', 'C2']


# ----- one command at a time -----

def test_busy_while_a_command_runs(client, monkeypatch):
    release = threading.Event()
    use_serial(monkeypatch, FakeSerial({'SXC': ['OK']}, release=release))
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
    use_serial(monkeypatch, FakeSerial({'?': ['Ceiling Rig Front', 'OK']}))
    body = client.get('/api/status').get_json()
    assert body['arduino_status'] == 'connected'
    assert body['rig_name'] == 'Ceiling Rig Front'
    assert body['command_timeout'] == pi.COMMAND_TIMEOUT
    assert body['max_command_timeout'] == pi.MAX_COMMAND_TIMEOUT
    assert body['app_version'] == pi.APP_VERSION
    assert body['cart'] == pi.CART


def test_probe_answered_without_ok_counts_as_connected(client, monkeypatch):
    # Firmware that answers `?` with its name only: alive, and no late OK is on its way,
    # so it must not leave the Pi waiting for one (desync) before every later command.
    monkeypatch.setattr(pi, 'PROBE_TIMEOUT', 0.05)
    fake = use_serial(monkeypatch, FakeSerial({'?': ['Camera Lift Rig'], 'SXP': ['Position = 5', 'OK']}))
    body = client.get('/api/status').get_json()
    assert body['arduino_status'] == 'connected' and body['rig_name'] == 'Camera Lift Rig'
    assert not pi._desynced
    fake.buffer.append('OK')        # an OK after all, but too late: must not end the next command
    body = client.post('/api/command', json={'command': 'SXP'}).get_json()
    assert body['arduino_response'] == ['Position = 5', 'OK']
    assert client.get('/api/ping').get_json()['rig_name'] == 'Camera Lift Rig'


@pytest.mark.parametrize('send', [lambda c: c.post('/api/ping'),
                                  lambda c: c.post('/api/command', json={'command': '?', 'timeout': 130})],
                         ids=['Test', 'typed ?'])
def test_a_question_mark_is_the_quick_probe_however_it_is_sent(client, monkeypatch, send):
    """Without OK it must not wait the command timeout, nor leave the next command waiting (desync)."""
    monkeypatch.setattr(pi, 'PROBE_TIMEOUT', 0.05)
    use_serial(monkeypatch, FakeSerial({'?': ['Camera Lift Rig'], 'SXP': ['12', 'OK']}))
    started = pi.time.monotonic()
    assert send(client).status_code == 200
    assert pi.time.monotonic() - started < 2 and not pi._desynced
    assert client.post('/api/command', json={'command': 'SXP'}).get_json()['arduino_response'] == ['12', 'OK']
    entry = client.get('/api/log').get_json()['log'][1]
    assert (entry['command'], entry['result'], entry['lines']) == ('?', None, ['Camera Lift Rig'])


def test_typed_question_mark_answer(client, monkeypatch):
    use_serial(monkeypatch, FakeSerial({'?': ['HAT rig', 'OK']}))
    body = client.post('/api/command', json={'command': '?'}).get_json()
    assert (body['arduino_result'], body['arduino_response']) == ('OK', ['HAT rig', 'OK'])


def test_test_waits_for_a_running_command(client, monkeypatch):
    monkeypatch.setattr(pi, '_job', {'command': 'SXH', 'started': pi.time.monotonic()})
    resp = client.post('/api/ping')
    assert resp.status_code == 409 and resp.get_json()['running']['command'] == 'SXH'


def test_silent_probe_is_disconnected(client, monkeypatch):
    monkeypatch.setattr(pi, 'PROBE_TIMEOUT', 0.05)
    use_serial(monkeypatch, FakeSerial({'?': []}))
    body = client.get('/api/status').get_json()
    assert body['arduino_status'] == 'disconnected'
    assert body['arduino_error'] == 'TIMEOUT_NO_TERMINAL'


def test_a_silent_probe_does_not_lock_the_pi_out(client, monkeypatch):
    """
    pi-01, after its Arduino restarted: one `?` got no answer at all. The Pi must ask again next
    time (and be connected once the Arduino answers), not wait forever for a late result that no
    `?` ever sends (DESYNC_RECOVERY_TIMEOUT on every status poll and every Test).
    """
    monkeypatch.setattr(pi, 'PROBE_TIMEOUT', 0.05)
    fake = use_serial(monkeypatch, FakeSerial({'?': []}))
    assert client.get('/api/status').get_json()['arduino_status'] == 'disconnected'
    assert not pi._desynced

    fake.script['?'] = ['Camera Lift Rig', 'OK']       # the Arduino is up now
    body = client.get('/api/status').get_json()
    assert (body['arduino_status'], body['rig_name']) == ('connected', 'Camera Lift Rig')
    assert fake.written == ['?', '?']
    assert client.post('/api/ping').status_code == 200


def test_a_late_answer_to_a_silent_probe_is_not_read_as_the_next_answer(client, monkeypatch):
    monkeypatch.setattr(pi, 'PROBE_TIMEOUT', 0.05)
    fake = use_serial(monkeypatch, FakeSerial({'?': [], 'SXP': ['12', 'OK']}))
    client.get('/api/status')
    fake.buffer.extend(['Camera Lift Rig', 'OK'])     # the `?` answer arrives after all, too late
    assert client.post('/api/command', json={'command': 'SXP'}).get_json()['arduino_response'] == ['12', 'OK']


def test_a_normal_command_without_ok_still_times_out(client, monkeypatch):
    # Only the probe may end without a result line: a move that never answers OK is a real timeout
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
    home = next(a for a in body['groups'][0]['actions'] if a['cmd'] == 'SXH')
    assert home['timeout'] == pi.COMMAND_TIMEOUT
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
    use_serial(monkeypatch, FakeSerial({'SXH': ['home x', 'OK']}))
    body = client.post('/api/command', json={'command': 'SXH'}).get_json()
    assert body['arduino_session'] == pi.arduino_session()


def test_heartbeat_going_backwards_starts_a_new_session(client, monkeypatch):
    monkeypatch.setattr(pi, '_last_heartbeat', {'millis': 50000, 'arduino_state': 'IDLE', 'received_at': 0})
    use_serial(monkeypatch, FakeSerial({'SXP': ['HB,1200,IDLE', '0', 'OK']}))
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


# ----- the local page is read only -----

def test_the_local_page_shows_this_pi_and_sends_nothing(client, monkeypatch):
    """Only the control center moves the rig: the Pi's own page shows status and the log, no controls."""
    fake = use_serial(monkeypatch, FakeSerial())
    page = client.get('/')
    assert page.status_code == 200
    html = page.get_data(as_text=True)
    assert pi.PI_ID in html and 'Recent commands' in html and 'Read only' in html
    assert '<input' not in html and 'data-action="cmd"' not in html and 'Ping Arduino' not in html
    assert fake.written == []


def test_the_local_page_script_only_reads():
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    script = open(os.path.join(root, 'static', 'app.js'), encoding='utf-8').read()
    assert "'POST'" not in script and 'method' not in script
    assert '/api/command' not in script and '/api/ping' not in script
    assert set(re.findall(r"api\('(/api/[a-z]+)'", script)) == {'/api/status', '/api/log'}
