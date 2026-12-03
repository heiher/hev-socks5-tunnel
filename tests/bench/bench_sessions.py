"""Connection setup rate and per-session memory."""
import socket
import time

from hevtest import benchlib as bl
from hevtest import client

# Each connection leaves an upstream socket of the tunnel in TIME_WAIT for
# 60s, all to the same SOCKS5 server, which is not on loopback where they
# could be reused: at most ip_local_port_range (28232 by default) can be made
# per minute, then the tunnel's connects fail and the clients are reset. Past
# about half of it, each connect gets slower searching for a free port. The
# measurements share that budget, so each one is capped to stay below it.
CONN_LIMIT = 2500

# Longer than the idle period after which a session releases its stack.
IDLE_WAIT = 2.5


def conn_rate(bed, host, secs, workers):
    end = time.time() + secs
    quota = CONN_LIMIT // workers

    def one(_):
        n = 0
        while n < quota and time.time() < end:
            s = client.tcp_connect(host, bed.P_PING, 10)
            s.sendall(b"x")
            s.recv(1)
            s.close()
            n += 1
        return n

    t0 = time.time()
    total = sum(bl.run_threads(workers, one))
    return total / (time.time() - t0)


def run(bed, rep, args):
    bl.raise_nofile()
    rep.group("tcp sessions")
    # the default handshake is request/response; pipeline sends everything
    # in one go, so both are reported
    for pipe in (False, True):
        mode = "pipeline" if pipe else "default"
        with bl.running(bed, socks5={"pipeline": pipe}) as (proc, smp):
            t0 = time.perf_counter()
            s = client.tcp_connect(bed.target4, bed.P_PING, 10)
            s.sendall(b"x")
            s.recv(1)
            ttfb = (time.perf_counter() - t0) * 1e3
            s.close()
            rep.add("tcp sessions", "new connection first byte (%s)" % mode,
                    ttfb, "ms")
            for workers in (1, 16):
                smp.start()
                rate = conn_rate(bed, bed.target4, args.duration, workers)
                st = smp.stop()
                rep.add("tcp sessions",
                        "connections/s x%d (%s)" % (workers, mode),
                        rate, "conn/s")
                rep.add("tcp sessions",
                        "tunnel cpu x%d (%s)" % (workers, mode),
                        st["cpu_pct"], "%")

    idle_rss(bed, rep, "tcp sessions", tcp_open, tcp_confirm)
    # a UDP session is opened by its first datagram, relayed in both modes
    for mode in ("udp", "tcp"):
        group = "udp-in-%s sessions" % mode
        rep.group(group)
        idle_rss(bed, rep, group, udp_open, udp_confirm, socks5={"udp": mode})


def tcp_open(bed):
    s = client.tcp_connect(bed.target4, bed.P_PING, 10)
    s.settimeout(15)
    s.sendall(b"x")
    return s


def tcp_confirm(bed, s):
    s.recv(1)


def udp_open(bed):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.settimeout(0.2)
    s.sendto(b"x", (bed.target4, bed.P_ECHO))
    return s


def udp_confirm(bed, s):
    # a datagram may be dropped in a burst of new sessions: resend it
    for _ in range(5):
        try:
            s.recv(1)
            return
        except TimeoutError:
            s.sendto(b"x", (bed.target4, bed.P_ECHO))
    raise TimeoutError("no reply from udp session")


def idle_rss(bed, rep, group, open_one, confirm, **over):
    # idle sessions are opened in batches and each batch is confirmed before
    # the next one, so a slow machine cannot overrun the setup path.
    with bl.running(bed, misc={"limit-nofile": 65535}, **over) as (proc, smp):
        base = bed.proc_stats(proc.pid).get("rss_kb", 0)
        n, batch = 1000, 100
        socks = []
        try:
            while len(socks) < n:
                new = []
                for _ in range(batch):
                    new.append(open_one(bed))
                socks += new
                for s in new:
                    confirm(bed, s)
            held = bed.proc_stats(proc.pid).get("rss_kb", 0)
            # an idle session releases its stack after 1 s
            time.sleep(IDLE_WAIT)
            idle = bed.proc_stats(proc.pid).get("rss_kb", 0)
        except OSError as e:
            print("  %d of %d sessions established before: %s" %
                  (len(socks), n, e))
            print("  --- tunnel log ---\n" + proc.log()[-2000:])
            held = bed.proc_stats(proc.pid).get("rss_kb", 0)
            idle = None
        finally:
            count = len(socks)
            for s in socks:
                s.close()
        rep.add(group, "rss idle", base / 1024.0, "MiB")
        rep.add(group, "rss with %d sessions" % count, held / 1024.0, "MiB")
        if count:
            rep.add(group, "rss per session", (held - base) / float(count),
                    "KiB")
        if count and idle is not None:
            rep.add(group, "rss per idle session (after %gs)" % IDLE_WAIT,
                    (idle - base) / float(count), "KiB")
