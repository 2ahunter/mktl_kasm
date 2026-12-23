"""The IM message format, taken from protocol.h.

All fields are big-endian (network byte order), with no padding:

    version      uint8
    seconds      uint32     time since the client started
    nanoseconds  uint32
    then, for each of NUM_CHANNELS channels:
        channel  uint8
        data     int16
    end_1        uint8
    end_2        uint8
"""

import pathlib
import re
import struct

HEADER = pathlib.Path(__file__).resolve().parent.parent / 'protocol.h'


def _read_define(text, name):
    match = re.search(r'^\s*#define\s+%s\s+(0[xX][0-9a-fA-F]+|\d+)\b' % name,
                      text, re.MULTILINE)
    if match is None:
        raise ValueError('%s has no simple "#define %s <number>"' % (HEADER, name))
    return int(match.group(1), 0)


# protocol.h stays the only place these are defined.
_text = HEADER.read_text()
NUM_CHANNELS = _read_define(_text, 'NUM_CHANNELS')
VERSION = _read_define(_text, 'PROTOCOL_VERSION')
END = (_read_define(_text, 'PROTOCOL_END_1'), _read_define(_text, 'PROTOCOL_END_2'))

MIN_CMD = -32768
MAX_CMD = 32767

_message = struct.Struct('>BII' + 'Bh' * NUM_CHANNELS + 'BB')
MESSAGE_SIZE = _message.size


def check_command(value):
    """Return value as an int, or raise ValueError if the IM can't accept it."""
    number = int(value)
    if number != value or not MIN_CMD <= number <= MAX_CMD:
        raise ValueError('command must be a whole number from %d to %d, not %r'
                         % (MIN_CMD, MAX_CMD, value))
    return number


def pack(values, elapsed_ns):
    """Build one message. values holds one command per channel, in order."""
    if len(values) != NUM_CHANNELS:
        raise ValueError('expected %d values, got %d' % (NUM_CHANNELS, len(values)))
    fields = []
    for channel, value in enumerate(values):
        fields += (channel, value)
    seconds, nanoseconds = divmod(elapsed_ns, 1_000_000_000)
    return _message.pack(VERSION, seconds, nanoseconds, *fields, *END)


def unpack(message):
    """Return (values, elapsed_ns), or raise ValueError if it is malformed."""
    if len(message) != MESSAGE_SIZE:
        raise ValueError('expected %d bytes, got %d' % (MESSAGE_SIZE, len(message)))
    version, seconds, nanoseconds, *fields = _message.unpack(message)
    if version != VERSION:
        raise ValueError('expected version %d, got %d' % (VERSION, version))
    if tuple(fields[-2:]) != END:
        raise ValueError('bad end bytes')
    if fields[0:-2:2] != list(range(NUM_CHANNELS)):
        raise ValueError('bad channel numbers')
    return fields[1:-2:2], seconds * 1_000_000_000 + nanoseconds


def unpack_reply(message, reply_format):
    """Decode a reply from the IM into a list of integers.

    text      one integer as ASCII text, e.g. b'-123'
    int16     one big-endian binary int16
    protocol  a full message, as in protocol.h
    """
    if reply_format == 'text':
        return [int(message.rstrip(b'\0'))]
    if reply_format == 'int16':
        if len(message) != 2:
            raise ValueError('expected 2 bytes, got %d' % len(message))
        return list(struct.unpack('>h', message))
    if reply_format == 'protocol':
        return unpack(message)[0]
    raise ValueError('unknown reply format %r' % (reply_format,))
