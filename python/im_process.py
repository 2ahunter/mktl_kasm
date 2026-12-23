"""Run IMClient in a process of its own, so nothing here can delay it.

    im = IMProcess('128.114.22.99', on_status=print)
    im.start()
    im.set_channel(3, 1200)
    im.stop()

The two processes share no memory. Commands go to the sender, and status
reports come back, through a pipe.
"""

import logging
import multiprocessing
import signal
import threading

import im_protocol as protocol
from im_client import IMClient

logger = logging.getLogger(__name__)

STATUS_SECONDS = 0.1


# ---- This half runs in the sender process ----

def _run(pipe, options):
    # Ctrl-C reaches both processes. Ignore it here: the parent will stop us.
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    signal.signal(signal.SIGTERM, lambda *_: _exit())
    logging.basicConfig(format='%(asctime)s %(threadName)s: %(message)s')

    client = IMClient(**options)
    finished = threading.Event()

    def report():
        while True:
            try:
                pipe.send(_status(client))
            except OSError:
                return                  # the parent has gone
            if finished.wait(STATUS_SECONDS):
                return

    client.start()
    reporter = threading.Thread(target=report, daemon=True)
    reporter.start()
    try:
        while True:
            action, value = pipe.recv()     # sleeps until there is something
            if action == 'set':
                client.set_all(value)
            elif action == 'sending':
                client.sending = value
            else:
                break                       # stop() was called
    except (EOFError, OSError):
        logger.error('the parent process has gone; stopping')
    finally:
        finished.set()
        client.stop()                   # saves the last command


def _exit():
    raise SystemExit


def _status(client):
    return {'sent': client.sent, 'send_errors': client.send_errors,
            'missed': client.missed, 'received': client.received,
            'last_sent': client.last_sent, 'last_reply': client.last_reply}


# ---- This half runs in your program ----

class IMProcess:
    """Takes the same options as IMClient, except commands.

    on_status(status), if given, is called about ten times a second, from a
    background thread.
    """

    def __init__(self, ip, on_status=None, **options):
        # Checks the options, and loads the last command, before we start.
        checked = IMClient(ip, **options)
        self._setpoints = checked.get_setpoints()
        checked._socket.close()

        self._on_status = on_status
        self._lock = threading.Lock()
        self.status = None

        # "spawn" starts a fresh Python. The Linux default, "fork", would copy
        # a process that already has mKTL's threads and sockets, which is unsafe.
        context = multiprocessing.get_context('spawn')
        self._pipe, self._child_pipe = context.Pipe()
        self._process = context.Process(target=_run, name='IM sender', daemon=True,
                                        args=(self._child_pipe, dict(options, ip=ip)))

    def start(self):
        self._process.start()
        self._child_pipe.close()        # so each side notices if the other dies
        # The first report proves that the sender is running.
        try:
            started = self._pipe.poll(10)
            self.status = self._pipe.recv() if started else None
        except (EOFError, OSError):
            self.status = None
        if self.status is None:
            self._process.terminate()
            raise RuntimeError('the sender process did not start; '
                               'its own error message is above')
        threading.Thread(target=self._read_status, daemon=True).start()

    def is_alive(self):
        return self._process.is_alive()

    def get_setpoints(self):
        return None if self._setpoints is None else list(self._setpoints)

    def set_all(self, values):
        values = [protocol.check_command(value) for value in values]
        if len(values) != protocol.NUM_CHANNELS:
            raise ValueError('expected %d values' % protocol.NUM_CHANNELS)
        with self._lock:
            self._send('set', values)
            self._setpoints = values

    def set_channel(self, channel, value):
        if not 0 <= channel < protocol.NUM_CHANNELS:
            raise ValueError('no such channel: %r' % (channel,))
        value = protocol.check_command(value)
        with self._lock:
            if self._setpoints is None:
                raise RuntimeError('no previous command is known; '
                                   'set every channel first')
            values = list(self._setpoints)
            values[channel] = value
            self._send('set', values)
            self._setpoints = values

    def set_sending(self, sending):
        """Pause or resume. While paused, the IM holds its last command."""
        with self._lock:
            self._send('sending', bool(sending))

    def _send(self, action, value=None):
        try:
            self._pipe.send((action, value))
        except OSError:
            raise RuntimeError('the sender process has stopped')

    def stop(self):
        """Stop sending. The IM is left holding the last command."""
        if self._process.pid is None:
            return                      # never started
        try:
            with self._lock:
                self._send('stop')
        except RuntimeError:
            pass                        # it has already stopped
        self._process.join(5)
        if self._process.is_alive():
            logger.error('the sender did not stop; terminating it')
            self._process.terminate()

    def _read_status(self):
        try:
            while True:
                self.status = self._pipe.recv()
                if self._on_status is not None:
                    try:
                        self._on_status(self.status)
                    except Exception:
                        logger.exception('on_status failed')
        except (EOFError, OSError):
            pass
