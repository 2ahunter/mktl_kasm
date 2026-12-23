"""End to end: a real mKTL daemon, its sender process, and an in-process IM."""

import os
import shutil
import signal
import subprocess
import sys
import threading
import time

import pytest

from test_im import N, Listener, wait_for

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG = '''[im]
ip = 127.0.0.1
port = %d
minimum = -20000
maximum = 20000
send_on_start = %s
'''


class Mirror:
    """Starts and stops the daemon, in a private home folder."""

    def __init__(self, folder):
        self.folder = folder
        self.im = Listener('int16')
        self.process = None
        self.log = folder / 'daemon.log'
        self.env = {**os.environ, 'PYTHONPATH': HERE, 'HOME': str(folder),
                    'MKTL_HOME': str(folder / 'mktl')}

    def launch(self, send_on_start='yes'):
        config = self.folder / 'test.ini'
        config.write_text(CONFIG % (self.im.port, send_on_start))
        mkd = shutil.which('mkd', path=os.path.dirname(sys.executable))
        with open(self.log, 'w') as log:
            return subprocess.Popen(
                [sys.executable, mkd, 'im', 'mirror', '--no-discovery',
                 '--module', 'imdaemon', '--appconfig', str(config)],
                env=self.env, stdout=log, stderr=log)

    def start(self, **options):
        self.process = self.launch(**options)
        self.wait_until_up()

    def wait_until_up(self):
        def up():
            assert self.process.poll() is None, self.log.read_text()
            return self.client('print(im["SENDRATE"].get(refresh=True))',
                               check=False).returncode == 0
        wait_for(up, timeout=20)

    def client(self, code, check=True):
        """Run client code in a new process, so nothing is cached."""
        return subprocess.run(
            [sys.executable, '-c', 'import mktl; im = mktl.get("im"); ' + code],
            env=self.env, check=check, capture_output=True, text=True, timeout=30)

    def stop(self, number=signal.SIGTERM):
        if self.process is not None:
            self.process.send_signal(number)
            self.process.wait(10)
            self.process = None

    def commands(self):
        return [values for values, _ in self.im.messages]


@pytest.fixture
def mirror(tmp_path):
    mirror = Mirror(tmp_path)
    yield mirror
    mirror.stop()
    mirror.im.close()


@pytest.fixture(scope='module')
def running(tmp_path_factory):
    """One daemon shared by the simpler tests, with a client in this process."""
    folder = tmp_path_factory.mktemp('shared')
    mirror = Mirror(folder)
    os.environ['MKTL_HOME'] = str(folder / 'mktl')
    mirror.start()
    import mktl
    mirror.store = mktl.get('im')
    yield mirror
    mirror.stop()
    mirror.im.close()


def test_setting_one_channel_leaves_the_others(running):
    running.store['CMD'].set([1] * N)
    running.store['CH3'].set(-1200)
    expected = [1] * N
    expected[3] = -1200
    wait_for(lambda: running.commands()[-1] == expected)
    wait_for(lambda: running.store['CMD'].value == expected)
    assert running.store['CH3'].formatted == '-1200'


def test_setting_all_channels_updates_each_item(running):
    values = list(range(-3, N - 3))
    running.store['CMD'].set(values)
    wait_for(lambda: running.commands()[-1] == values)
    for n in range(N):
        wait_for(lambda: running.store['CH%d' % n].value == values[n])


@pytest.mark.parametrize('key, value', [
    ('CH0', 20001), ('CH0', -20001), ('CH0', 1.5), ('CH0', 'up'),
    ('CMD', [0] * (N - 1)), ('CMD', [0] * (N - 1) + [20001]), ('CMD', 5),
])
def test_bad_commands_change_nothing(running, key, value):
    running.store['CMD'].set([7] * N)
    with pytest.raises(RuntimeError):
        running.store[key].set(value)
    time.sleep(0.1)
    assert running.commands()[-1] == [7] * N
    assert running.store['CMD'].get(refresh=True) == [7] * N


@pytest.mark.parametrize('key', ['REPLY', 'CONNECTED', 'SENDRATE', 'SENT',
                                 'RECEIVED', 'MISSED', 'SENDERRS'])
def test_readonly_items(running, key):
    with pytest.raises(RuntimeError, match='not a settable item'):
        running.store[key].set(1)


def test_telemetry(running):
    running.store['CMD'].set([-321] * N)
    wait_for(lambda: running.store['REPLY'].value == -321)
    wait_for(lambda: running.store['CONNECTED'].value is True)
    wait_for(lambda: running.store['SENDRATE'].value > 500)


def test_simultaneous_sets_are_all_kept(running):
    running.store['CMD'].set([0] * N)
    threads = [threading.Thread(target=running.store['CH%d' % n].set, args=(n + 50,))
               for n in range(N)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    expected = [n + 50 for n in range(N)]
    wait_for(lambda: running.commands()[-1] == expected)
    wait_for(lambda: running.store['CMD'].value == expected)


def test_pausing(running):
    running.store['CMD'].set([5] * N)
    running.store['SENDING'].set(False)
    time.sleep(0.2)
    count = len(running.im.messages)
    running.store['CMD'].set([6] * N)
    wait_for(lambda: running.store['CONNECTED'].value is False)
    assert len(running.im.messages) == count
    running.store['SENDING'].set(True)
    wait_for(lambda: running.commands()[-1] == [6] * N)


def test_first_run_sends_nothing_until_a_command(mirror):
    mirror.start()
    time.sleep(1)
    assert mirror.commands() == []
    mirror.client('im["CH1"].set(9)')
    wait_for(mirror.commands)
    assert mirror.commands()[0] == [0, 9] + [0] * (N - 2)


@pytest.mark.parametrize('number', [signal.SIGTERM, signal.SIGINT])
def test_restart_resumes_without_a_jump(mirror, number):
    values = [100 + n for n in range(N)]
    mirror.start()
    mirror.client('im["CMD"].set(%r)' % values)
    wait_for(mirror.commands)
    mirror.stop(number)
    assert mirror.commands()[-1] == values      # not zero on the way out

    mirror.im.messages.clear()
    mirror.start()
    wait_for(lambda: len(mirror.commands()) > 100)
    assert all(command == values for command in mirror.commands())
    assert str(values) in mirror.client('print(im["CMD"].get())').stdout


def test_starting_paused(mirror):
    mirror.start()
    mirror.client('im["CMD"].set([4] * %d)' % N)
    wait_for(mirror.commands)
    mirror.stop()
    mirror.im.messages.clear()
    mirror.start(send_on_start='no')
    time.sleep(1)
    assert mirror.commands() == []
    assert '[4, 4' in mirror.client('print(im["CMD"].get())').stdout
    mirror.client('im["SENDING"].set(True)')
    wait_for(lambda: mirror.commands() and mirror.commands()[0] == [4] * N)


def test_dead_sender_is_reported(mirror):
    mirror.start()
    mirror.client('im["CMD"].set([4] * %d)' % N)
    children = subprocess.run(['pgrep', '-P', str(mirror.process.pid), '-f',
                               'spawn_main'], capture_output=True, text=True)
    os.kill(int(children.stdout.split()[0]), signal.SIGKILL)
    wait_for(lambda: 'has stopped' in
             mirror.client('im["CH0"].set(1)', check=False).stderr, timeout=10)
    wait_for(lambda: mirror.client(
        'print(im["SENDRATE"].get(), im["CONNECTED"].get())').stdout.split()
        == ['0', 'False'], timeout=10)


def test_second_sender_is_refused(mirror):
    mirror.start()
    other = subprocess.run(
        [sys.executable, os.path.join(HERE, 'im_client.py'), '-i', '127.0.0.1',
         '-p', str(mirror.im.port), '-b', '0'],
        env=mirror.env, cwd=str(mirror.folder), capture_output=True, text=True)
    assert 'already sending' in other.stderr
    assert mirror.commands() == []
