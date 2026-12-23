"""Send timed commands to the IM and record its replies.

    python im_client.py -i 127.0.0.1 -b -1000 -e 1000 -s 10

The options match the C program, except that the last command is remembered:
without -b, each channel starts from the value it was last sent, never from
zero. IMClient can also be imported; im_process.py does that.
"""

import argparse
import csv
import fcntl
import json
import logging
import os
import pathlib
import socket
import threading
import time

import im_protocol as protocol

logger = logging.getLogger(__name__)

DEFAULT_IP = '128.114.22.99'
DEFAULT_PORT = 5001
MIN_PERIOD_NS = 500_000             # 500 microseconds, i.e. 2 kHz
DEFAULT_CSV = 'testing/UDP_client_test_data.csv'
DEFAULT_STATE_DIR = pathlib.Path.home() / '.im'


class LastCommand:
    """Remembers the last command sent to one IM, in a small JSON file.

    There is one file per address and port, so values from testing against the
    fake IM are never sent to the real one.
    """

    def __init__(self, address, state_dir=None):
        name = 'last_command_%s_%d.json' % (address[0].replace(':', '-'), address[1])
        self.path = pathlib.Path(state_dir or DEFAULT_STATE_DIR) / name

    def load(self):
        """Return the saved values, or None if nothing was ever saved."""
        try:
            text = self.path.read_text()
        except FileNotFoundError:
            return None
        try:
            values = [protocol.check_command(v) for v in json.loads(text)]
            if len(values) != protocol.NUM_CHANNELS:
                raise ValueError('expected %d values, got %d'
                                 % (protocol.NUM_CHANNELS, len(values)))
        except (ValueError, TypeError) as e:
            # Do not guess what the mirror is doing; let a person decide.
            raise RuntimeError('cannot use saved commands in %s: %s' % (self.path, e))
        return values

    def lock(self):
        """Refuse to run two senders at once; they would fight over the mirror.

        The lock lasts until the returned file is closed or the process ends.
        It covers one user on one computer, not other machines.
        """
        self.path.parent.mkdir(parents=True, exist_ok=True)
        file = open(self.path.with_suffix('.lock'), 'w')
        try:
            fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            file.close()
            raise RuntimeError('another program is already sending to this IM')
        return file

    def save(self, values):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix('.tmp')
        with open(temporary, 'w') as file:
            json.dump(list(values), file)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, self.path)    # all or nothing, even in a crash


def resolve(ip, port):
    return socket.getaddrinfo(ip, port, type=socket.SOCK_DGRAM)[0]


class IMClient:
    """Owns the socket and the two threads, UDP_send and UDP_recv.

    commands is any iterable that gives one list of channel values per tick.
    Sending stops when it runs out. If it is None, the client sends the current
    setpoints on every tick until stop() is called; change them at any time
    with set_channel() or set_all().

    Setpoints begin as the last command sent to this IM. If there is none, the
    client sends nothing until set_all() is called. Set sending to False to
    pause: the IM then receives nothing, and new setpoints wait.
    """

    def __init__(self, ip, port=DEFAULT_PORT, period_ns=MIN_PERIOD_NS,
                 commands=None, csv_path=None, reply_format='int16',
                 state_dir=None, sending=True):
        if period_ns < MIN_PERIOD_NS:
            raise ValueError('period must be at least %d ns' % MIN_PERIOD_NS)

        self.period_ns = period_ns
        self.commands = self._setpoints_forever() if commands is None else commands
        self.csv_path = csv_path
        self.reply_format = reply_format
        self.sending = sending

        self._setpoints_lock = threading.Lock()

        # Statistics, and the newest reply.
        self.sent = self.send_errors = self.missed = 0
        self.received = self.undecoded = 0
        self.worst_late_ns = 0
        self.send_seconds = 0.0
        self.last_reply = None

        # connect() on a UDP socket sends nothing. It fixes the destination,
        # and makes the system discard packets from any other address.
        family, kind, proto, _, address = resolve(ip, port)
        self._last_command = LastCommand(address, state_dir)
        self._setpoints = self._last_command.load()     # None if unknown
        self._saved = self._setpoints
        self.last_sent = None
        self._socket = socket.socket(family, kind, proto)
        self._socket.connect(address)
        self._socket.settimeout(0.1)    # how often UDP_recv checks for stop()

        self._stop_sending = threading.Event()
        self._stop_receiving = threading.Event()
        self._sender = threading.Thread(target=self.UDP_send, name='UDP_send',
                                        daemon=True)
        self._receiver = threading.Thread(target=self.UDP_recv, name='UDP_recv',
                                          daemon=True)
        self._saver = threading.Thread(target=self._save_loop, name='saver',
                                       daemon=True)

    # ---- Setpoints ----

    def set_channel(self, channel, value):
        if not 0 <= channel < protocol.NUM_CHANNELS:
            raise ValueError('no such channel: %r' % (channel,))
        value = protocol.check_command(value)
        with self._setpoints_lock:
            if self._setpoints is None:
                # A message always carries every channel, so we would have to
                # invent values for the others.
                raise RuntimeError('no previous command is known; '
                                   'set every channel first')
            # Replace the list, so UDP_send never sees a half-made change.
            updated = list(self._setpoints)
            updated[channel] = value
            self._setpoints = updated

    def set_all(self, values):
        values = [protocol.check_command(value) for value in values]
        if len(values) != protocol.NUM_CHANNELS:
            raise ValueError('expected %d values, got %d'
                             % (protocol.NUM_CHANNELS, len(values)))
        with self._setpoints_lock:
            self._setpoints = values

    def get_setpoints(self):
        """Return a list, or None if no command is known yet."""
        return None if self._setpoints is None else list(self._setpoints)

    def _setpoints_forever(self):
        while True:
            yield self._setpoints if self.sending else None

    # ---- Remembering the last command ----

    def _save(self):
        values = self.last_sent
        if values is not None and values != self._saved:
            try:
                self._last_command.save(values)
                self._saved = values
            except OSError as e:
                logger.error('could not save the last command: %s', e)

    def _save_loop(self):
        # A thread of its own, because writing to disk would delay UDP_send.
        while not self._stop_receiving.wait(0.5):
            self._save()

    # ---- Starting and stopping ----

    def start(self):
        self._lock_file = self._last_command.lock()
        self._start_ns = time.monotonic_ns()
        self._receiver.start()          # first, so no reply is missed
        self._sender.start()
        self._saver.start()

    def wait(self, linger=0.2):
        """Wait until sending ends, then linger for the last replies."""
        self._sender.join()
        time.sleep(linger)
        self._stop_receiving.set()
        self._receiver.join()
        self._saver.join()
        self._save()
        self._socket.close()
        self._lock_file.close()

    def stop(self):
        """Stop sending. The IM is left holding the last command it received."""
        self._stop_sending.set()
        self.wait()

    # ---- The two threads ----

    def UDP_send(self):
        first = deadline = time.monotonic_ns()
        try:
            for values in self.commands:
                if self._stop_sending.is_set():
                    break

                now = time.monotonic_ns()
                self.worst_late_ns = max(self.worst_late_ns, now - deadline)
                try:
                    if values is not None:      # None: paused, or none known
                        self._socket.send(
                            protocol.pack(values, now - self._start_ns))
                        self.sent += 1
                        self.last_sent = values
                except OSError as e:
                    # Usually nothing is listening. Keep trying: the IM may
                    # be restarting.
                    self.send_errors += 1
                    if self.send_errors == 1:
                        logger.warning('send failed: %s', e)

                # Deadlines are a fixed period apart, so small delays do not
                # add up. After a long delay, start afresh rather than send a
                # burst of packets to catch up.
                deadline += self.period_ns
                now = time.monotonic_ns()
                if now > deadline:
                    self.missed += 1
                    deadline = now + self.period_ns
                time.sleep((deadline - now) / 1e9)
        except Exception:
            logger.exception('UDP_send stopped')
        finally:
            self.send_seconds = (time.monotonic_ns() - first) / 1e9

    def UDP_recv(self):
        file = writer = None
        try:
            if self.csv_path is not None:
                path = pathlib.Path(self.csv_path)
                path.parent.mkdir(parents=True, exist_ok=True)
                file = open(path, 'w', newline='')
                writer = csv.writer(file)
                columns = (['ch%d' % n for n in range(protocol.NUM_CHANNELS)]
                           if self.reply_format == 'protocol' else ['value'])
                writer.writerow(['elapsed_s', 'raw_hex'] + columns)

            while not self._stop_receiving.is_set():
                try:
                    message = self._socket.recv(2048)
                except socket.timeout:
                    continue
                except OSError:         # e.g. "connection refused": no IM yet
                    time.sleep(0.01)
                    continue

                elapsed = (time.monotonic_ns() - self._start_ns) / 1e9
                self.received += 1
                try:
                    values = protocol.unpack_reply(message, self.reply_format)
                    self.last_reply = values
                except ValueError as e:
                    values = []         # the raw bytes are still recorded
                    self.undecoded += 1
                    if self.undecoded == 1:
                        logger.warning('reply %r is not in "%s" format (%s); '
                                       'try another --reply-format',
                                       message, self.reply_format, e)
                if writer is not None:
                    writer.writerow(['%.6f' % elapsed, message.hex()] + values)
        except Exception:
            logger.exception('UDP_recv stopped')
        finally:
            if file is not None:
                file.close()

    def summary(self):
        rate = self.sent / self.send_seconds if self.send_seconds else 0
        return ('sent %d (%.0f per second), send errors %d, missed deadlines %d, '
                'worst lateness %.0f us\nreceived %d, undecoded %d'
                % (self.sent, rate, self.send_errors, self.missed,
                   self.worst_late_ns / 1000, self.received, self.undecoded))


def ramp(starts, end, stride):
    """Step each channel from its own start towards end, never going past it.

    Channels that arrive early wait there for the others.
    """
    paths = [range(start, end + (1 if end >= start else -1),
                   stride if end >= start else -stride) for start in starts]
    for step in range(max(map(len, paths))):
        yield [path[min(step, len(path) - 1)] for path in paths]


def main():
    def command(text):
        return protocol.check_command(int(text))

    def positive(text):
        if int(text) <= 0:
            raise ValueError
        return int(text)

    parser = argparse.ArgumentParser(description='Ramp every IM channel together.')
    parser.add_argument('-i', '--ip', default=DEFAULT_IP)
    parser.add_argument('-p', '--port', type=int, default=DEFAULT_PORT)
    parser.add_argument('-b', '--begin', type=command,
                        help='first command (default: the last one sent)')
    parser.add_argument('-e', '--end', type=command,
                        help='last command (default: stay at the first)')
    parser.add_argument('-s', '--stride', type=positive, default=1)
    parser.add_argument('-t', '--period', type=int, default=MIN_PERIOD_NS,
                        help='nanoseconds between commands (default %(default)s)')
    parser.add_argument('-o', '--output', default=DEFAULT_CSV)
    parser.add_argument('--reply-format', default='int16',
                        choices=('text', 'int16', 'protocol'))
    args = parser.parse_args()
    if args.period < MIN_PERIOD_NS:
        parser.error('period must be at least %d ns' % MIN_PERIOD_NS)

    logging.basicConfig(format='%(asctime)s %(threadName)s: %(message)s')

    if args.begin is not None:
        starts = [args.begin] * protocol.NUM_CHANNELS
    else:
        starts = LastCommand(resolve(args.ip, args.port)[4]).load()
        if starts is None:
            parser.error('no command has been sent to this IM yet, so give '
                         'a starting value with -b')
        print('starting from the last command sent:', starts)
    commands = [starts] if args.end is None else ramp(starts, args.end, args.stride)

    client = IMClient(args.ip, args.port, args.period, commands,
                      args.output, args.reply_format)
    try:
        client.start()
    except RuntimeError as e:
        raise SystemExit(str(e))
    try:
        client.wait()
    except KeyboardInterrupt:
        client.stop()
    print(client.summary())
    print('replies are in', args.output)


if __name__ == '__main__':
    main()
