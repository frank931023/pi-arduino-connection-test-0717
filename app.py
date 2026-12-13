"""
Raspberry Pi 端 - 接收 PC 指令並控制 Arduino

主要作為 Arduino 控制端點：等待來自 PC 控制中心的 API 請求，再把指令轉發給 Arduino。
另外在 / 提供一個唯讀的本機網頁（templates/index.html）：這台 Pi 的 Arduino 狀態與最近的指令，不能送指令。

Arduino 韌體協定:
  - 每個指令的回應是多行純文字,最後一行是結果:`OK` = 完成,`ERROR` = 失敗或有問題。
    查詢指令(SXP、EGP、RP…)先回數值那一行,再回 `OK`。
    中間可能安靜好幾秒(校正動作是阻塞的),不能用「多久沒回應」判斷指令結束。
  - 例外:升降機(ESP)收到 82–182 cm 以外的值時回 `Range must be between 82cm to 182cm`,
    這一行本身就代表失敗(後面若還有 `ERROR` / `OK` 也一併讀掉,見 REJECTIONS)。
  - 結果行之後韌體會印提示字元 `>> `(後面沒有換行),它會黏在下一個回應的第一行前面,
    讀每一行時先拿掉(見 PROMPT_RE)。
  - 韌體會不定期主動插入心跳行 `HB,<millis>,<IDLE|BUSY>`,任何時候都可能出現
    (包含指令回應正中間),必須濾掉,不算進回應內容也不能當結尾訊號。
  - 指令逾時後,遲到的結果行可能還在路上,下一個指令送出前必須先讀到它,
    否則後面每個回應都會錯開一格。

沒接 Arduino 也能啟動：序列埠開不起來時 Flask 照常服務，/api/status 回報
arduino_status=disconnected，接上後下一個請求自動重連（docker-compose 掛的是整個 /dev，
所以插拔、重新編號都不需要重建容器）。

⚠ 狀態都在這個程序的記憶體裡（序列埠握把、指令鎖），只能跑單一程序：
  gunicorn 必須是 1 個 worker（用 --threads 增加並行），見 Dockerfile。
"""
import collections
import os
import re
import secrets
import threading
import time

from flask import Flask, jsonify, render_template, request
import serial

import commands

app = Flask(__name__)

PORT = os.getenv('SERIAL_PORT', '/dev/ttyUSB0')
BAUD_RATE = int(os.getenv('BAUD_RATE', '115200'))
PI_ID = os.getenv('PI_ID', 'pi-001')  # 用於識別不同的 Raspberry Pi
# 這台 Pi 控制哪一種車（每種車的韌體指令不同），決定 /api/commands 給哪一份指令表（見 commands.py）。
# 沒填或填錯直接拒絕啟動：靜靜退回某個預設值的話，網頁會顯示一堆這台車根本沒有的按鈕。
CART = os.getenv('CART', '').strip().lower()
if CART not in commands.CARTS:
    raise RuntimeError(f"CART={CART!r} is not supported; use one of: {', '.join(commands.CARTS)}")
APP_VERSION = os.getenv('APP_VERSION', 'dev')  # image build 時寫入（git commit），PC 端顯示用
# 單一指令最長容許耗時。真機校正是低速模式,走完整個行程單趟可能超過 30 秒,
# 所以預設值要比模擬版(數秒)寬鬆很多,個別請求仍可用 `timeout` 欄位覆蓋。
COMMAND_TIMEOUT = float(os.getenv('COMMAND_TIMEOUT', '130'))
# 請求可指定的 timeout 上限。PC 端從 /api/status 讀這兩個值，不自己寫死。
MAX_COMMAND_TIMEOUT = float(os.getenv('MAX_COMMAND_TIMEOUT', '300'))
# `?`(問機台名稱):狀態檢查、Test、自訂指令打 `?` 都一樣——最多等 PROBE_TIMEOUT,
# 有回話就算數(有沒有 OK 都行,見 send_command 的 reply_is_enough)。要短:等待期間序列埠被佔住。
PROBE = '?'
PROBE_TIMEOUT = 3.0
MAX_COMMAND_LENGTH = 64
# 指令紀錄（GET /api/log）保留最近幾筆。PC 控制中心的指令區就是讀這裡，
# 所以不論從哪裡送（PC 控制中心、ACQUA、腳本），重新整理後都還看得到。
LOG_SIZE = 50
# 附在靜態檔網址後面：更新後瀏覽器一定拿新的 JS/CSS，不會用舊快取呼叫改過的 API
ASSET_VERSION = str(int(time.time()))

ser = None
# Flask 是多執行緒的，序列埠一次只能有一個請求在用
_serial_lock = threading.Lock()
_last_connect_attempt = 0.0
RECONNECT_INTERVAL = 5.0  # 秒；避免每個請求都重試而拖慢回應

# 一行回應若是這些之一,指令就結束了,它就是回報給 PC 的結果(arduino_result)。
RESULTS = ('OK', 'ERROR')
# 也當成結束的行(開頭比對):韌體直接拒絕,不一定再補一行 ERROR。
REJECTIONS = ('Range must be between',)
# 拒絕訊息之後最多再等這麼久,把可能跟著來的 ERROR / OK 一併讀掉,免得留給下一個指令。
REJECTION_GRACE = 0.5
# 韌體的提示字元 `>> `:沒拿掉的話下一個指令只回 `OK` 時會讀成 `>> OK`,永遠等不到結尾。
PROMPT_RE = re.compile(r'^(?:>+\s*)+')

# 上一個指令逾時、沒讀到結果行就是 desync 狀態:那個遲到的結果行
# 可能還在路上,必須在下一個指令送出前先讀掉,否則回應永遠錯位。
_desynced = False

# The last `?` probe got an answer but no result line (firmware that only prints its name).
# Nothing is running then, so the input buffer is cleared before the next command, in case an
# OK turned up after we stopped waiting (it would be taken as the end of that command).
_flush_before_next = False

# 從心跳行順便得知的最新狀態,只在指令執行期間剛好收到心跳時才會更新
# (這裡沒有背景執行緒持續讀取,閒置時的心跳不會被消耗到)。
_last_heartbeat = {"millis": None, "arduino_state": None, "received_at": None}

_HB_RE = re.compile(r'^HB,(-?\d+),(IDLE|BUSY)$')

# 每次 Arduino 重開機就換一個值。重開機之後韌體忘了每一軸在哪裡（開機時把當下位置當成 0），
# PC 控制中心比對這個值，決定某一軸要不要先歸位才能移動到絕對位置。
# 兩種重開機都算：
#   - 打開序列埠（DTR 會讓 Mega 重開機）：容器重啟、Pi 重開、USB 拔插後重連
#   - 心跳的 millis 倒退：Arduino 自己重開（例如斷電）
# 前綴是這個程序啟動時的亂數，程序重啟後的值一定跟之前不同。
_BOOT_ID = secrets.token_hex(3)
_arduino_restarts = 0


def arduino_session():
    return f"{_BOOT_ID}-{_arduino_restarts}"


def _arduino_restarted():
    global _arduino_restarts
    _arduino_restarts += 1

# 正在執行的指令（不論來自 PC 控制中心、ACQUA 或腳本）。同一時間只允許一個：
#   - 第二個指令立刻回 409，而不是在序列埠鎖上排隊到逾時
#   - /api/status 看到有指令在跑就直接回 busy，不去搶序列埠（否則會等到逾時，被 PC 誤判離線）
_job_lock = threading.Lock()
_job = None  # {"command": str, "started": monotonic}


def _begin_job(cmd):
    global _job
    with _job_lock:
        if _job is not None:
            return False
        _job = {"command": cmd, "started": time.monotonic()}
        return True


def _end_job():
    global _job
    with _job_lock:
        _job = None


_log_lock = threading.Lock()
_log = collections.deque(maxlen=LOG_SIZE)   # newest last
_log_seq = 0


def _log_begin(cmd):
    """A new entry for a command that is about to be sent; its "lines" fill while it runs."""
    global _log_seq
    with _log_lock:
        _log_seq += 1
        entry = {"id": _log_seq, "command": cmd, "at": time.time(), "started": time.monotonic(),
                 "lines": [], "result": None, "error": None, "seconds": None}
        _log.append(entry)
        return entry


def _log_end(entry, connected, result):
    with _log_lock:
        entry["seconds"] = round(time.monotonic() - entry["started"], 1)
        if connected:
            entry["result"] = result["terminal"]
        else:
            entry["error"] = result


def command_log():
    """Newest first, as GET /api/log returns it (a running command has seconds None)."""
    with _log_lock:
        return [{"id": e["id"], "command": e["command"], "at": e["at"], "lines": list(e["lines"]),
                 "result": e["result"], "error": e["error"],
                 "seconds": e["seconds"] if e["seconds"] is not None
                 else round(time.monotonic() - e["started"], 1),
                 "running": e["seconds"] is None}
                for e in reversed(_log)]


def current_job():
    """正在跑的指令 {"command", "seconds"}，沒有則 None。"""
    with _job_lock:
        if _job is None:
            return None
        return {"command": _job["command"], "seconds": round(time.monotonic() - _job["started"], 1)}


def _record_heartbeat(line):
    """解析 HB,<millis>,<IDLE|BUSY>,順便偵測 millis 是否倒退(代表 Arduino 重開過)。"""
    m = _HB_RE.match(line)
    if not m:
        return
    millis = int(m.group(1))
    prev = _last_heartbeat["millis"]
    if prev is not None and millis < prev:
        print(f"[{PI_ID}] 偵測到 Arduino uptime 倒退 ({prev}ms -> {millis}ms)，可能已重開機", flush=True)
        _arduino_restarted()
    _last_heartbeat["millis"] = millis
    _last_heartbeat["arduino_state"] = m.group(2)
    _last_heartbeat["received_at"] = time.monotonic()


def _connect_serial():
    """建立 Serial 連線。呼叫端必須持有 _serial_lock。"""
    global ser, _last_connect_attempt, _desynced

    if ser and ser.is_open:
        return True

    now = time.monotonic()
    if now - _last_connect_attempt < RECONNECT_INTERVAL:
        return False
    _last_connect_attempt = now

    try:
        print(f"[{PI_ID}] Connecting to Arduino on {PORT} at {BAUD_RATE}...", flush=True)
        ser = serial.Serial(PORT, BAUD_RATE, timeout=1)
        time.sleep(3)  # 開啟序列埠會觸發 DTR 重開機，等開機流程跑完
        ser.reset_input_buffer()  # 這時還沒有指令在跑，可以放心把開機雜訊(如 READY)清掉
        _desynced = False
        _arduino_restarted()  # 開序列埠 = Arduino 剛重開機，位置全部歸零
        print(f"[{PI_ID}] Arduino Connected!", flush=True)
        return True
    except Exception as e:
        print(f"[{PI_ID}] Arduino not available on {PORT}: {e} (will retry on the next request)", flush=True)
        ser = None
        return False


def open_serial():
    """只確認序列埠開得起來，不代表 Arduino 會回話"""
    with _serial_lock:
        return _connect_serial()


def _decode(raw):
    """One line from the Arduino, without the `>> ` prompt in front of it ('' if nothing is left)."""
    return PROMPT_RE.sub('', raw.decode('utf-8', errors='replace').strip())


def _result_of(line):
    """'OK' / 'ERROR' when this line ends a command, else None."""
    if line in RESULTS:
        return line
    if line.startswith(REJECTIONS):
        return 'ERROR'
    return None


def _read_until_terminal(deadline, lines=None):
    """
    持續讀行直到出現結果行(OK / ERROR / 拒絕訊息,見 RESULTS、REJECTIONS),或超過 deadline。
    心跳行(HB,...)會被濾掉，不算進回傳的 lines，也不能當結尾訊號。
    lines: 讀到的行即時加進這個 list(指令紀錄用它顯示跑到一半的回應)。

    呼叫端必須持有 _serial_lock。回傳 (reached_terminal, lines, result)。
    """
    lines = [] if lines is None else lines
    while time.monotonic() < deadline:
        raw = ser.readline()  # ser.timeout 很短(1 秒)，讀不到東西就回來讓外層檢查 deadline
        if not raw:
            continue
        line = _decode(raw)
        if not line:
            continue
        if line.startswith('HB,'):
            _record_heartbeat(line)
            continue
        lines.append(line)
        result = _result_of(line)
        if result is None:
            continue
        if line not in RESULTS:
            _read_trailing_result(lines)
        return True, lines, result
    return False, lines, None


def _read_trailing_result(lines):
    """After a rejection message: take an OK / ERROR that follows right away, if any."""
    saved, ser.timeout = ser.timeout, REJECTION_GRACE
    try:
        raw = ser.readline()
    finally:
        ser.timeout = saved
    line = _decode(raw)
    if line in RESULTS:
        lines.append(line)


def send_command(cmd, timeout=None, reply_is_enough=False, lines=None):
    """
    送出指令給 Arduino，讀到結果行(`OK` / `ERROR` / 拒絕訊息)才算完成。

    回傳 (ok, result)：
      ok=False -> result 是錯誤原因字串，呼叫端應回 503
                  (PC 端只看 HTTP status 判斷 Pi/Arduino 是否可用)。
      ok=True  -> result 是 {"lines": [...], "terminal": "OK"|"ERROR"}。
                  terminal 是韌體自己回報的結果，不是連線狀態——
                  "ERROR" 代表指令沒做成，連線本身仍是好的，所以 ok 仍是 True。

    reply_is_enough (the `?` probe only): any answer proves the Arduino is alive. If it never
    ends with a result line, return ok with terminal None; with no answer at all, a timeout.
    Never a desync: `?` moves nothing, so a late answer is just flushed before the next command,
    and waiting for one would block every later command (and every later `?`) for good.
    lines: filled as the answer arrives (see _read_until_terminal).
    """
    global ser, _desynced, _flush_before_next

    timeout = COMMAND_TIMEOUT if timeout is None else timeout

    with _serial_lock:
        if not _connect_serial():
            return False, "SERIAL_DISCONNECTED"

        try:
            if _desynced:
                # 上一個指令逾時了，它的結果行可能還在路上。
                # 送新指令前要先讀到那個遲到的結尾訊號，下面讀到的才會是這次指令的回應。
                resynced, _, _ = _read_until_terminal(time.monotonic() + timeout)
                if not resynced:
                    return False, "DESYNC_RECOVERY_TIMEOUT"
                _desynced = False
            if _flush_before_next:
                ser.reset_input_buffer()
                _flush_before_next = False

            # 依 Arduino 韌體要求，必須以 \n 結尾
            ser.write(f"{cmd}\n".encode('utf-8'))
            reached, lines, terminal = _read_until_terminal(time.monotonic() + timeout, lines)
        except Exception as e:
            # USB 被拔掉之類的情況：關掉握把，下次請求才會重新連線
            try:
                ser.close()
            except Exception:
                pass
            ser = None
            return False, f"ERROR: {e}"

        if not reached:
            if reply_is_enough:
                # `?` moves nothing, so no result is worth waiting for: drop whatever arrives late
                # and ask again next time. Waiting for it instead (desync) locked the Pi out for good
                # when the Arduino never answered (e.g. a `?` sent while it was still booting).
                _flush_before_next = True
                if lines:
                    return True, {"lines": lines, "terminal": None}
                return False, "TIMEOUT_NO_TERMINAL"
            _desynced = True
            return False, "TIMEOUT_NO_TERMINAL"

    return True, {"lines": lines, "terminal": terminal}


def request_payload():
    """
    取得請求內容，支援 JSON 與 form。

    Flask 2.3 的 request.json 在 Content-Type 不是 application/json 時會拋 415，
    所以不能寫成 `request.json or request.form`。

    回傳 None 代表 body 缺少或不是合法 JSON——要跟「格式對但欄位沒填」分開回報，
    否則編碼壞掉的請求會得到 "Missing command" 這種找錯方向的訊息。
    """
    data = request.get_json(silent=True)
    if isinstance(data, dict):
        return data
    if request.form:
        return request.form
    return None


def parse_timeout(data):
    """回傳 (timeout 或 None, 錯誤訊息)。None = 用預設的 COMMAND_TIMEOUT。"""
    raw = data.get('timeout')
    if raw in (None, ''):
        return None, None
    try:
        timeout = float(raw)
    except (TypeError, ValueError):
        return None, f"Invalid timeout value: {raw!r}"
    if not 0 < timeout <= MAX_COMMAND_TIMEOUT:
        return None, f"Timeout must be more than 0 and at most {MAX_COMMAND_TIMEOUT:g} seconds"
    return timeout, None


def rig_name(lines):
    """The `?` answer: the first line that is not the result line."""
    return next((line for line in lines if _result_of(line) is None), None)


def ok(**data):
    return jsonify({"status": "success", "pi_id": PI_ID, **data})


def fail(message, http_status, **data):
    return jsonify({"status": "error", "pi_id": PI_ID, "error": message, **data}), http_status


def busy_response(job):
    return fail("BUSY", 409, running=job)


# ===== 本機網頁 =====

@app.route('/')
def index():
    """單台 Pi 的唯讀網頁（英文介面、風格同 PC 控制中心）：狀態與最近的指令。要動機構請用 PC 控制中心。"""
    return render_template('index.html', pi_id=PI_ID, cart_label=commands.CARTS[CART]['label'],
                           serial_port=PORT, baud_rate=BAUD_RATE,
                           command_timeout=COMMAND_TIMEOUT, app_version=APP_VERSION,
                           v=ASSET_VERSION)


# ===== API 端點 =====

@app.route('/api/health', methods=['GET'])
def health():
    """程序存活檢查（Docker healthcheck / Ansible 用）。不碰序列埠，所以永遠很快。"""
    return ok(app_version=APP_VERSION, cart=CART)


@app.route('/api/commands', methods=['GET'])
def command_catalog():
    """韌體指令表，PC 控制中心用它產生按鈕（見 commands.py）。"""
    return ok(**commands.catalog(CART, COMMAND_TIMEOUT))


@app.route('/api/status', methods=['GET'])
def status():
    """
    回傳此 Pi 的狀態。PC 端靠這個決定要顯示哪種燈號。

    這裡會真的送一次 `?`(查詢天車名稱)，而不是只檢查序列埠開得起來——韌體沒
    燒錄或 BAUD_RATE 設錯時，埠一樣開得成功但 Arduino 永遠不回話。只看 is_open
    的話 PC 會顯示綠燈，燈卻不會亮。

    有指令正在跑時不送 `?`，直接回 arduino_status=busy 和正在跑的指令。

    無論 Arduino 死活都回 200：這是「狀態回報」端點，Flask 活著就算成功，
    Arduino 的狀態放在 arduino_status 欄位。
    """
    body = {
        "app_version": APP_VERSION,
        "cart": CART,
        "command_timeout": COMMAND_TIMEOUT,
        "max_command_timeout": MAX_COMMAND_TIMEOUT,
    }

    job = current_job()
    if job:
        body.update(arduino_status="busy", running=job)
    else:
        connected, result = send_command(PROBE, timeout=PROBE_TIMEOUT, reply_is_enough=True)
        if connected:
            body.update(arduino_status="connected", rig_name=rig_name(result["lines"]))
        else:
            # 方便直接看出是沒接、還是沒回話
            body.update(arduino_status="disconnected", arduino_error=result)

    # 心跳只在指令執行期間剛好收到才會更新，所以可能是舊的或根本沒有
    if _last_heartbeat["millis"] is not None:
        body["heartbeat"] = {
            "millis": _last_heartbeat["millis"],
            "arduino_state": _last_heartbeat["arduino_state"],
            "seconds_ago": round(time.monotonic() - _last_heartbeat["received_at"], 1),
        }
    body["arduino_session"] = arduino_session()
    return ok(**body)


@app.route('/api/ping', methods=['GET', 'POST'])
def ping():
    """
    測試 Arduino 連線，送 `?` 查詢天車名稱作為存活確認。
    有人按了 Test 才會呼叫這裡，所以記進指令紀錄（/api/status 每幾秒的 `?` 不記）。
    """
    outcome = run_logged(PROBE)
    if outcome is None:
        return busy_response(current_job())
    connected, result = outcome
    if not connected:
        return fail(result, 503)
    return ok(rig_name=rig_name(result["lines"]),
              arduino_response=result["lines"], arduino_session=arduino_session())


@app.route('/api/log', methods=['GET'])
def log():
    """
    The last LOG_SIZE commands (POST /api/command, from anywhere), newest first, each with the
    Arduino's answer so far: {"id", "command", "at" (epoch s), "lines", "result" ("OK" | "ERROR" |
    None), "error" (why nothing came back, e.g. TIMEOUT_NO_TERMINAL), "seconds", "running"}.
    "now" is this Pi's clock, so a client can tell an entry's age even if its own clock differs.
    A Test (/api/ping) is in it; the status probes (`?` every few seconds) are not. A `?` answered
    without a result line has result None and error None.
    """
    return ok(log=command_log(), running=current_job(), now=time.time())


def run_logged(cmd, timeout=None):
    """
    The one way a person's command reaches the Arduino (/api/command, and Test = /api/ping):
    one at a time, and listed in the command log. `?` is always the quick probe: PROBE_TIMEOUT at
    most and any answer counts, so a firmware that answers it without OK never blocks the port.
    Returns send_command's (connected, result), or None when another command is running.
    """
    if not _begin_job(cmd):
        return None
    entry = _log_begin(cmd)
    connected, result = False, "ERROR: the command did not finish"
    try:
        if cmd == PROBE:
            connected, result = send_command(cmd, timeout=PROBE_TIMEOUT, reply_is_enough=True,
                                              lines=entry["lines"])
        else:
            connected, result = send_command(cmd, timeout=timeout, lines=entry["lines"])
    finally:
        _end_job()
        _log_end(entry, connected, result)
    return connected, result


@app.route('/api/command', methods=['POST'])
def command():
    """
    接收自訂命令直接發給 Arduino，例如 {"command": "SXMA,500", "timeout": 40}。

    韌體的完整協定(多行回應、OK / ERROR 收尾、心跳過濾)見檔案開頭註解。
    每個指令都記進指令紀錄(GET /api/log)。
    `timeout`(秒，選填，上限 MAX_COMMAND_TIMEOUT)覆蓋預設的 COMMAND_TIMEOUT。
    同一時間只跑一個指令，前一個還沒結束時回 409。
    """
    data = request_payload()
    if data is None:
        return fail("Invalid or missing request body", 400)

    cmd = str(data.get('command', '')).strip()
    if not cmd:
        return fail("Missing command", 400)
    if len(cmd) > MAX_COMMAND_LENGTH or any(c in cmd for c in '\r\n'):
        # 指令後面會補 \n 原樣寫進 Serial：夾帶換行等於一次送兩個指令，
        # 這裡卻只等一個 OK，之後的回應就全部錯位。
        return fail(f"Command must be one line, at most {MAX_COMMAND_LENGTH} characters", 400)

    timeout, error = parse_timeout(data)
    if error:
        return fail(error, 400)

    outcome = run_logged(cmd, timeout)
    if outcome is None:
        return busy_response(current_job())
    connected, result = outcome
    if not connected:
        return fail(result, 503, command=cmd)
    return ok(command=cmd,
              # "OK" 或 "ERROR"(沒做成，原因在 arduino_response);`?` 只回名稱、沒有 OK 時是 None
              arduino_result=result["terminal"],
              arduino_response=result["lines"],    # 完整多行回應，逐行陣列
              # 這個指令執行完時 Arduino 的開機識別；跟之前不同 = 中途重開過（見 arduino_session）
              arduino_session=arduino_session())


# 啟動時先試連一次，讓 log 立刻顯示 Arduino 狀態（失敗也不擋 Flask 啟動）
open_serial()

if __name__ == '__main__':
    # 開發用；正式環境（Docker）由 gunicorn 啟動，見 Dockerfile
    print(f"[{PI_ID}] Starting Flask server...", flush=True)
    app.run(host='0.0.0.0', port=5000, debug=False, threaded=True)
