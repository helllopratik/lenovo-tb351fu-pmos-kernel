#!/usr/bin/env python3
# Issue 41 bridge: /dev/stpbt (MTK BT HCI transport) <-> PTY master
#
# Why a pty: hci_uart (kernel N_HCI_UART ldisc) only binds to TTYs, and the
# MTK stpbt driver is a plain chardev. btattach opens the PTY SLAVE, forces
# the ldisc, and the kernel hci_uart layer talks to our pump through the
# pty master side. Stock-equivalent: the Android HAL was the hci host with
# direct fd access; here the pump + btattach do the same job.
#
# Lifecycle:
#   open /dev/stpbt          -> triggers [MTK-BT]BT_open -> WMT OPID(3) BT-on
#                               + firmware + STP ready (whole trigger)
#   stay open forever        -> like the wmtshim fd holder
#   select() pump both ways  -> bytes are plain H4 both sides (module decode)
#   SIGTERM = cleanup close  -> module auto BT func_off + STP release
#
# IMPORTANT: /dev/stpbt treats every write() as one STP payload, i.e. one
# complete HCI packet.  The old code copied 512-byte chunks from the pty
# straight into the chardev; a 612-byte A2DP ACL packet therefore arrived as
# 512 + 100 bytes in two separate STP packets.  The firmware parsed the tail
# as a new HCI packet, corrupted SDP/AVDTP, and finally asserted in
# hcit_mtk_uart.c.  Keep an H4 parser on the pty->stpbt direction and write
# exactly one complete packet per write().
import errno
import os
import select
import signal
import time

DEV = "/dev/stpbt"
LOG = "/tmp/btbridge.log"
POLL = 1.0          # seconds
READ_SIZE = 4096    # pty reads; packet boundaries are recovered below
MAX_PACKET = 4096   # sanity cap for a single HCI packet

fd = None
stop = False


def log(msg):
    with open(LOG, "a") as f:
        f.write("%s %s\n" % (time.strftime("%H:%M:%S"), msg))


def on_term(signum, frame):
    global stop
    stop = True


def hci_packet_len(buf):
    """Return the full H4 packet length.

    None means "need more bytes"; -1 means "not a valid H4 packet type".
    buf is a bytearray whose first byte is the HCI packet type.
    """
    if not buf:
        return None
    typ = buf[0]
    if typ == 0x01:                     # HCI Command
        if len(buf) < 4:
            return None
        return 4 + buf[3]
    if typ == 0x02:                     # HCI ACL
        if len(buf) < 5:
            return None
        return 5 + int.from_bytes(buf[3:5], "little")
    if typ == 0x03:                     # HCI SCO
        if len(buf) < 4:
            return None
        return 4 + buf[3]
    if typ == 0x04:                     # HCI Event
        if len(buf) < 3:
            return None
        return 3 + buf[2]
    if typ == 0x05:                     # HCI ISO
        # H4 type + Handle(2) + [Timestamp(4)] + Data_Length(2).
        # The TS bit is bit 6 of the second handle byte.
        if len(buf) < 3:
            return None
        hdr = 9 if (buf[2] & 0x40) else 5
        if len(buf) < hdr:
            return None
        return hdr + int.from_bytes(buf[hdr - 2:hdr], "little")
    return -1


def open_stp():
    """Open /dev/stpbt (also the BT-on trigger) and return success."""
    global fd
    try:
        fd = os.open(DEV, os.O_RDWR | os.O_NOCTTY)
    except OSError as e:
        log("stpbt open failed: %s" % e)
        fd = None
        return False
    log("bridge: stpbt fd=%d opened (BT-on trigger sent)" % fd)
    print("BTBRIDGE: " + DEV + " opened fd=%d" % fd, flush=True)
    return True


def close_stp():
    """Close the chardev without letting a stale fd reach select()."""
    global fd
    if fd is not None:
        try:
            os.close(fd)
        except OSError:
            pass
        fd = None


def write_all(out_fd, data):
    """Write all bytes, handling short writes and EINTR/EAGAIN."""
    view = memoryview(data)
    while view:
        try:
            n = os.write(out_fd, view)
        except InterruptedError:
            continue
        except BlockingIOError:
            select.select([], [out_fd], [], POLL)
            continue
        if n <= 0:
            raise OSError(errno.EIO, "short write")
        view = view[n:]


def main():
    global fd, stop
    signal.signal(signal.SIGTERM, on_term)
    signal.signal(signal.SIGINT, on_term)

    # PTY pair first so btattach can find it
    m, s = os.openpty()
    slave_path = os.ttyname(s)
    # keep slave open in THIS process too (so kernel keeps master->slave pipe)
    # but btattach will open it again for ldisc attach; keeping ours adds ref
    log("bridge: pty master=%d slave=%s" % (m, slave_path))
    print("BTBRIDGE: pty slave = %s" % slave_path, flush=True)

    open_stp()

    total_rx = 0
    total_tx = 0
    pkt_tx = 0
    max_tx_pkt = 0
    pending = bytearray()

    try:
        while not stop:
            # A transient EIO from the MTK chardev must not tear down the pty:
            # btattach/hci0 stay alive and the bridge reopens the transport.
            if fd is None:
                time.sleep(1)
                if stop:
                    break
                if open_stp():
                    # Anything buffered before the reset belongs to the old
                    # firmware session; the kernel HCI layer will resend.
                    pending.clear()
                continue
            try:
                r, _, _ = select.select([m, fd], [], [], POLL)
            except (OSError, ValueError) as e:
                log("select failed: %s; reopening stpbt" % e)
                close_stp()
                pending.clear()
                continue
            for sr in r:
                if fd is None:
                    break
                if sr == fd:
                    try:
                        d = os.read(fd, READ_SIZE)
                    except OSError as e:
                        log("stpbt read failed: %s; reopening" % e)
                        close_stp()
                        pending.clear()
                        break
                    if not d:
                        log("stpbt EOF; reopening")
                        close_stp()
                        pending.clear()
                        break
                    total_rx += len(d)
                    write_all(m, d)
                elif sr == m:
                    try:
                        d = os.read(m, READ_SIZE)
                    except OSError as e:
                        log("pty read failed: %s" % e)
                        stop = True
                        break
                    if not d:
                        log("pty EOF")
                        stop = True
                        break
                    total_tx += len(d)
                    pending.extend(d)

                    # Send only complete HCI packets to /dev/stpbt.  One
                    # write() == one STP payload == one HCI packet.
                    while pending:
                        plen = hci_packet_len(pending)
                        if plen == -1:
                            # Unknown/garbled type: drop one byte and resync
                            # rather than stalling the whole bridge forever.
                            log("bad H4 type 0x%02x, dropping byte" % pending[0])
                            del pending[0]
                            continue
                        if plen is None:
                            break
                        if plen > MAX_PACKET:
                            log("oversized H4 packet %d, dropping byte" % plen)
                            del pending[0]
                            continue
                        if len(pending) < plen:
                            break
                        pkt = bytes(pending[:plen])
                        del pending[:plen]
                        try:
                            write_all(fd, pkt)
                        except OSError as e:
                            log("stpbt write failed (pkt=%d): %s; reopening"
                                % (plen, e))
                            close_stp()
                            pending.clear()
                            break
                        pkt_tx += 1
                        if plen > max_tx_pkt:
                            max_tx_pkt = plen
                        if pkt_tx % 1000 == 0:
                            log("tx pkts=%d max=%d pending=%d"
                                % (pkt_tx, max_tx_pkt, len(pending)))
                    if stop or fd is None:
                        break
    finally:
        log("bridge: closing (rx=%d tx=%d pkts_tx=%d max_tx=%d)"
            % (total_rx, total_tx, pkt_tx, max_tx_pkt))
        close_stp()
        os.close(m)
        os.close(s)


if __name__ == "__main__":
    main()
