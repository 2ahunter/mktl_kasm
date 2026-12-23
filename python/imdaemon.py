"""mKTL daemon for the IM, the adaptive mirror's interface module.

    PYTHONPATH=. mkd im mirror --module imdaemon --appconfig im.ini

    mk set im.CH3=1200
    mk set im.CMD='[0, 0, 0, 1200, 0, 0, 0, 0]'
    mk watch im.CMD im.CONNECTED

The 2 kHz sending is done by a separate process; see im_process.py. This
daemon passes it new commands, and publishes what it reports back.
"""

import configparser
import logging
import threading
import time

import mktl

import im_protocol as protocol
from im_process import IMProcess

logger = logging.getLogger(__name__)

CHANNELS = ['CH%d' % n for n in range(protocol.NUM_CHANNELS)]


class Daemon(mktl.Daemon):

    im = None

    # ---- Starting up: mKTL calls these in this order ----

    def parse_options(self, options):
        config = configparser.ConfigParser()
        with open(options.appconfig) as file:
            config.read_file(file)
        section = config['im']

        self.minimum = protocol.check_command(section.getint('minimum'))
        self.maximum = protocol.check_command(section.getint('maximum'))
        self.sending = section.getboolean('send_on_start')
        self.lock = threading.Lock()

        self.im = IMProcess(section['ip'], port=section.getint('port'),
                            sending=self.sending, on_status=self.status_arrived)

        # The last command from an earlier run. If there is none, use zero,
        # which is where the IM puts the mirror when it starts. Those zeros
        # are not sent; they only fill in the channels nobody has set yet.
        self.command = self.im.get_setpoints() or [0] * protocol.NUM_CHANNELS

    def describe_items(self):
        limits = ' Allowed: %d to %d.' % (self.minimum, self.maximum)

        def readonly(description, units=None):
            item = {'description': description, 'type': 'numeric', 'settable': False}
            if units:
                item['units'] = units
            return item

        items = {
            'CMD': {'description': 'Commands for all channels, set together.' + limits,
                    'type': 'numeric array'},
            'SENDING': {'description': 'Off pauses sending; the IM holds its last '
                                       'command, and new commands wait.',
                        'type': 'boolean', 'enumerators': {'0': 'Off', '1': 'On'}},
            'CONNECTED': {'description': 'Has the IM replied in the last second?',
                          'type': 'boolean', 'enumerators': {'0': 'No', '1': 'Yes'},
                          'initial': False, 'settable': False},
            'REPLY': readonly('Newest reply from the IM, sampled at 10 Hz.'),
            'SENDRATE': readonly('Messages sent per second.', 'Hz'),
            'SENT': readonly('Messages sent since the daemon started.'),
            'RECEIVED': readonly('Replies received since the daemon started.'),
            'MISSED': readonly('Send deadlines missed since the daemon started.'),
            'SENDERRS': readonly('Failed sends since the daemon started.'),
        }
        # No 'format': mKTL's %d rounds negative whole numbers wrongly.
        for n, key in enumerate(CHANNELS):
            items[key] = {'description': 'Command for channel %d.' % n + limits,
                          'type': 'numeric'}
        items['SENDRATE']['interval'] = 1       # polls perform_get() each second
        return items

    def setup(self):
        self.add_item(Command, 'CMD', self)
        for n, key in enumerate(CHANNELS):
            self.add_item(Channel, key, self, n)
        self.add_item(Sending, 'SENDING', self)
        self.add_item(SendRate, 'SENDRATE', self)

    def setup_final(self):
        self.publish_command()
        self.store['SENDING'].value = self.sending
        self.im.start()

    def cleanup(self):
        """Runs on shutdown. The IM is left holding the last command."""
        if self.im is not None:
            self.im.stop()

    # ---- Commands ----

    def set_command(self, change):
        """Apply change(values), send the result, and publish it.

        The lock keeps simultaneous requests from undoing each other.
        """
        with self.lock:
            values = list(self.command)
            change(values)
            for value in values:
                protocol.check_command(value)
            self.im.set_all(values)
            self.command = values
            self.publish_command()

    def check_limits(self, value):
        value = protocol.check_command(value)
        if not self.minimum <= value <= self.maximum:
            raise ValueError('command must be from %d to %d, not %d'
                             % (self.minimum, self.maximum, value))
        return value

    def publish_command(self):
        # mKTL only broadcasts the values that changed.
        self.store['CMD'].publish(self.command)
        for key, value in zip(CHANNELS, self.command):
            self.store[key].publish(value)

    # ---- Reports from the sender process, ten times a second ----

    def status_arrived(self, status):
        for key in ('SENT', 'RECEIVED', 'MISSED'):
            self.store[key].value = status[key.lower()]
        self.store['SENDERRS'].value = status['send_errors']
        reply = status['last_reply']
        if reply is not None:
            self.store['REPLY'].value = reply[0]


class Command(mktl.Item):
    """All channels at once."""

    def __init__(self, store, key, daemon):
        super().__init__(store, key)
        self.daemon = daemon
        self.publish_on_set = False     # set_command() publishes instead
        self.log_on_set = False         # this may be set many times a second

    def validate(self, values):
        if len(values) != protocol.NUM_CHANNELS:
            raise ValueError('expected %d values, got %d'
                             % (protocol.NUM_CHANNELS, len(values)))
        return [self.daemon.check_limits(value) for value in values]

    def perform_set(self, new_values):
        def change(values):
            values[:] = new_values
        self.daemon.set_command(change)


class Channel(mktl.Item):
    """One channel; the others keep their values."""

    def __init__(self, store, key, daemon, number):
        super().__init__(store, key)
        self.daemon = daemon
        self.number = number
        self.publish_on_set = False
        self.log_on_set = False

    def validate(self, value):
        return self.daemon.check_limits(value)

    def perform_set(self, value):
        def change(values):
            values[self.number] = value
        self.daemon.set_command(change)


class Sending(mktl.Item):

    def __init__(self, store, key, daemon):
        super().__init__(store, key)
        self.daemon = daemon

    def perform_set(self, value):
        self.daemon.im.set_sending(value)


class SendRate(mktl.Item):
    """Polled every second. Also decides CONNECTED, from the same counters."""

    def __init__(self, store, key, daemon):
        super().__init__(store, key)
        self.daemon = daemon
        self.previous = None

    def perform_get(self):
        # Never raise here: an exception would end mKTL's polling thread.
        now = time.monotonic()
        status = self.daemon.im.status
        if status is None:
            return None
        if self.previous is None:
            self.previous = now, status
            return None
        then, before = self.previous
        if now - then < 0.5:
            return None                 # an extra request; too soon to measure
        self.previous = now, status
        self.store['CONNECTED'].value = status['received'] > before['received']
        return round((status['sent'] - before['sent']) / (now - then))
