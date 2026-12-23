"""Pretend to be the IM: check each message and reply to it.

    python fake_im.py [--port 5001] [--reply-format int16] [--show]

Like the real IM, it starts with every channel at zero. --show prints the
channel values when they change (at most ten times a second).

The reply is channel 0's command, so you can see the round trip working.
Press Ctrl-C for a summary.
"""

import argparse
import socket
import struct
import time

import im_protocol as protocol


def make_reply(message, values, reply_format):
    if reply_format == 'text':
        return str(values[0]).encode()
    if reply_format == 'int16':
        return struct.pack('>h', values[0])
    return message


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--port', type=int, default=5001)
    parser.add_argument('--reply-format', default='int16',
                        choices=('text', 'int16', 'protocol'))
    parser.add_argument('--show', action='store_true')
    args = parser.parse_args()

    server = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    server.bind(('127.0.0.1', args.port))
    server.settimeout(0.2)
    print('fake IM listening on 127.0.0.1 port', args.port, flush=True)

    arrivals, bad, values = [], 0, [0] * protocol.NUM_CHANNELS
    shown, shown_at = None, 0
    try:
        while True:
            try:
                message, sender = server.recvfrom(2048)
            except socket.timeout:
                message = None
            if args.show and values != shown and time.monotonic() - shown_at > 0.1:
                print(time.strftime('%H:%M:%S'), values, flush=True)
                shown, shown_at = values, time.monotonic()
            if message is None:
                continue
            arrivals.append(time.monotonic())
            try:
                values, _ = protocol.unpack(message)
            except ValueError as e:
                bad += 1
                print('bad message:', e, flush=True)
                continue
            server.sendto(make_reply(message, values, args.reply_format), sender)
    except KeyboardInterrupt:
        pass

    print('\n%d messages, %d bad; last values: %s' % (len(arrivals), bad, values))
    gaps = sorted(b - a for a, b in zip(arrivals, arrivals[1:]))
    if gaps:
        print('gap between messages: median %.0f us, 99%% under %.0f us, worst %.0f us'
              % tuple(1e6 * gaps[int(f * (len(gaps) - 1))] for f in (.5, .99, 1)))


if __name__ == '__main__':
    main()
