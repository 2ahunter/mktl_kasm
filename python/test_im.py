"""Run with: pytest. Everything stays on this computer (127.0.0.1)."""

import csv
import socket
import threading
import time

import pytest

import im_protocol as protocol
from fake_im import make_reply
import im_client
from im_client import IMClient, LastCommand

N = protocol.NUM_CHANNELS


def ramp(start, end, stride):
    return im_client.ramp([start] * N, end, stride)


@pytest.fixture(autouse=True)
def private_state(tmp_path, monkeypatch):
    """Keep tests away from your real saved commands in ~/.im."""
    monkeypatch.setattr(im_client, 'DEFAULT_STATE_DIR', tmp_path / 'state')


# ---- Message format ----

def test_message_bytes_match_protocol_h():
    message = protocol.pack([-1] + [258] * (N - 1), 3_000_000_005)
    expected = '02' '00000003' '00000005' '00ffff'
    expected += ''.join('%02x0102' % n for n in range(1, N))
    assert message.hex() == expected + 'dead'


def test_unpack_reverses_pack():
    values = [protocol.MIN_CMD, protocol.MAX_CMD] + [0] * (N - 2)
    assert protocol.unpack(protocol.pack(values, 1_999_999_999)) == (values, 1_999_999_999)


@pytest.mark.parametrize('position, name', [(0, 'version'), (9, 'channel'), (-1, 'end')])
def test_damaged_messages_are_rejected(position, name):
    message = bytearray(protocol.pack([0] * N, 0))
    message[position] ^= 0xFF
    with pytest.raises(ValueError, match=name):
        protocol.unpack(bytes(message))


@pytest.mark.parametrize('value', [32768, -32769, 1.5])
def test_bad_commands_are_rejected(value):
    with pytest.raises(ValueError):
        protocol.check_command(value)


# ---- Ramp ----

def test_ramp():
    first = lambda *args: [values[0] for values in ramp(*args)]
    assert first(0, 10, 5) == [0, 5, 10]
    assert first(10, 0, 5) == [10, 5, 0]
    assert first(0, 9, 5) == [0, 5]         # never goes past the end
    assert first(7, 7, 1) == [7]


def test_ramp_from_different_starts():
    steps = list(im_client.ramp([0, 4] + [2] * (N - 2), 2, 1))
    assert [step[:3] for step in steps] == [[0, 4, 2], [1, 3, 2], [2, 2, 2]]


# ---- Client, over a real socket ----

class Listener:
    """A small in-process IM that remembers what it was sent."""

    def __init__(self, reply_format):
        self.socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.socket.bind(('127.0.0.1', 0))
        self.socket.settimeout(0.05)
        self.port = self.socket.getsockname()[1]
        self.reply_format = reply_format
        self.messages = []
        self.running = True
        self.thread = threading.Thread(target=self.run)
        self.thread.start()

    def run(self):
        while self.running:
            try:
                message, sender = self.socket.recvfrom(2048)
            except socket.timeout:
                continue
            values, elapsed = protocol.unpack(message)
            self.messages.append((values, elapsed))
            self.socket.sendto(make_reply(message, values, self.reply_format), sender)

    def close(self):
        self.running = False
        self.thread.join()
        self.socket.close()


@pytest.fixture
def listen():
    listeners = []

    def start(reply_format='int16'):
        listeners.append(Listener(reply_format))
        return listeners[-1]

    yield start
    for listener in listeners:
        listener.close()


def wait_for(condition, timeout=5):
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, 'timed out'
        time.sleep(0.01)


@pytest.mark.parametrize('reply_format', ['text', 'int16', 'protocol'])
def test_ramp_arrives_and_replies_are_logged(listen, tmp_path, reply_format):
    im = listen(reply_format)
    log = tmp_path / 'new_folder' / 'replies.csv'
    client = IMClient('127.0.0.1', im.port, commands=ramp(-100, 100, 1),
                      csv_path=log, reply_format=reply_format)
    client.start()
    client.wait()

    assert [values for values, _ in im.messages] == list(ramp(-100, 100, 1))
    times = [elapsed for _, elapsed in im.messages]
    assert times == sorted(times)

    rows = list(csv.reader(open(log)))[1:]
    assert [int(row[2]) for row in rows] == list(range(-100, 101))
    assert client.undecoded == 0


def test_setpoints_are_repeated_until_stopped(listen):
    im = listen()
    client = IMClient('127.0.0.1', im.port)
    client.set_all([0] * N)
    client.start()
    wait_for(lambda: len(im.messages) > 20)
    client.set_channel(3, 1234)
    wait_for(lambda: im.messages[-1][0][3] == 1234)
    assert sum(im.messages[-1][0]) == 1234      # other channels untouched
    client.stop()
    count = len(im.messages)
    time.sleep(0.2)
    assert len(im.messages) == count


def test_wrong_reply_format_is_reported_but_still_logged(listen, tmp_path):
    im = listen('int16')
    log = tmp_path / 'replies.csv'
    client = IMClient('127.0.0.1', im.port, commands=ramp(5, 5, 1),
                      csv_path=log, reply_format='text')
    client.start()
    client.wait()
    assert client.undecoded == 1
    assert list(csv.reader(open(log)))[1][1] == '0005'


def test_client_survives_a_missing_im(listen):
    unused = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    unused.bind(('127.0.0.1', 0))
    port = unused.getsockname()[1]
    unused.close()
    client = IMClient('127.0.0.1', port, commands=ramp(1, 200, 1))
    client.start()
    client.wait()
    assert client.sent + client.send_errors == 200


# ---- Remembering the last command ----

def test_nothing_is_sent_when_no_command_is_known(listen):
    im = listen()
    client = IMClient('127.0.0.1', im.port)
    client.start()
    with pytest.raises(RuntimeError, match='every channel'):
        client.set_channel(0, 5)
    time.sleep(0.2)
    client.stop()
    assert im.messages == []


def test_restart_resumes_the_last_command(listen):
    im = listen()
    values = list(range(100, 100 + N))
    client = IMClient('127.0.0.1', im.port)
    client.set_all(values)
    client.start()
    wait_for(lambda: im.messages)
    client.stop()

    im.messages.clear()
    client = IMClient('127.0.0.1', im.port)
    client.start()
    wait_for(lambda: len(im.messages) > 20)
    client.stop()
    assert all(sent == values for sent, _ in im.messages)   # zero never appears


def test_each_im_has_its_own_saved_command(tmp_path):
    LastCommand(('127.0.0.1', 5001), tmp_path).save([7] * N)
    assert LastCommand(('127.0.0.1', 5001), tmp_path).load() == [7] * N
    assert LastCommand(('128.114.22.99', 5001), tmp_path).load() is None


@pytest.mark.parametrize('text', ['', '[1, 2]', '{}', '[99999]'])
def test_damaged_saved_command_is_an_error(tmp_path, text):
    last = LastCommand(('127.0.0.1', 5001), tmp_path)
    last.save([0] * N)
    last.path.write_text(text)
    with pytest.raises(RuntimeError, match='cannot use'):
        last.load()
