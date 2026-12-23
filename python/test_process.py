"""The sender in its own process."""

import os
import signal
import subprocess
import sys

import pytest

from im_client import LastCommand
from im_process import IMProcess
from test_im import N, listen, wait_for       # listen is a fixture


@pytest.fixture
def im(listen):
    return listen()


def test_commands_status_and_resume(im, tmp_path):
    process = IMProcess('127.0.0.1', port=im.port, state_dir=tmp_path)
    process.start()
    with pytest.raises(RuntimeError, match='every channel'):
        process.set_channel(0, 1)
    process.set_all([10] * N)
    process.set_channel(3, -500)
    expected = [10] * N
    expected[3] = -500
    wait_for(lambda: im.messages and im.messages[-1][0] == expected)
    wait_for(lambda: process.status and process.status['last_reply'] == [10])
    process.stop()
    assert not process.is_alive()

    im.messages.clear()
    process = IMProcess('127.0.0.1', port=im.port, state_dir=tmp_path)
    process.start()
    wait_for(lambda: len(im.messages) > 20)
    process.stop()
    assert all(values == expected for values, _ in im.messages)


def test_sender_stops_and_saves_if_the_parent_is_killed(im, tmp_path):
    code = ('import sys, time; from im_process import IMProcess\n'
            'if __name__ == "__main__":\n'
            '    p = IMProcess("127.0.0.1", port=%d, state_dir=%r)\n'
            '    p.start(); p.set_all([42] * %d); time.sleep(60)\n'
            % (im.port, str(tmp_path), N))
    script = tmp_path / 'parent.py'
    script.write_text(code)
    here = os.path.dirname(os.path.abspath(__file__))
    parent = subprocess.Popen([sys.executable, str(script)],
                              env={**os.environ, 'PYTHONPATH': here},
                              stderr=subprocess.DEVNULL)
    wait_for(lambda: im.messages)
    os.kill(parent.pid, signal.SIGKILL)
    parent.wait()

    saved = LastCommand(('127.0.0.1', im.port), tmp_path)
    wait_for(lambda: saved.load() == [42] * N)

    def quiet():
        import time
        count = len(im.messages)
        time.sleep(0.3)
        return len(im.messages) == count
    wait_for(quiet)
