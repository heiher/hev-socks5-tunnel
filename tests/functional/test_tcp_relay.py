"""TCP relay edge cases: closes, half-closes, resets, backpressure and
cleanup, in both directions.  Most cases use the script target (see
targets.h_script): the far end runs a list of steps and reports what it
received through the ctrl port, so each side's view can be checked."""
import concurrent.futures as cf
import os
import signal
import socket
import threading
import time

from hevtest import client
from hevtest.case import TunnelTestCase

K = 1024
M = 1024 * K
EMPTY = client.digest(b"")

# Sizes that leave data queued in the tunnel when the connection closes.
# With the buffers of small_buffers() the kernel holds a few hundred KiB on
# the way to the target; the tunnel's lwIP window (128 KiB) sits on top.
# Only the sizes in between leave the tunnel holding data at the very
# moment both sides are closed, so sweep across them, in parallel.
SWEEP = list(range(64 * K, 1536 * K + 1, 32 * K))


class TcpRelayTest(TunnelTestCase):

    # --- helpers -------------------------------------------------------
    def script(self, token, steps, host=None, timeout=10.0):
        return client.script(host or self.t4, self.bed.P_SCRIPT, token,
                             steps, timeout)

    def result(self, token, timeout=10.0):
        return client.script_result(self.t4, self.bed.P_CTRL, token, timeout)

    def small_buffers(self):
        """Small socket buffers on both sides, so that a slow reader backs
        data up into the tunnel instead of the kernel."""
        for side in ("client", "server"):
            for key, val in (("net.ipv4.tcp_wmem", "4096 16384 16384"),
                             ("net.ipv4.tcp_rmem", "4096 65536 65536")):
                old = self.bed.sysctl(side, key, val)
                self.require(old is not None, "cannot set " + key)
                self.addCleanup(self.bed.sysctl, side, key, old)

    def parallel(self, fn, args, workers=64):
        with cf.ThreadPoolExecutor(workers) as ex:
            return list(ex.map(fn, args))

    def cpu(self, tun):
        return self.bed.proc_stats(tun.proc.pid).get("cpu_s", 0.0)

    def assert_alive(self, tun):
        self.assertTrue(tun.proc.alive(), "tunnel died (exit %s):\n%s"
                        % (tun.proc.popen.returncode, tun.log()))
        self.assertTrue(client.tcp_echo(self.t4, self.bed.P_ECHO, 100000))

    # --- the far end closes --------------------------------------------
    def test_server_close_after_send(self):
        # the data before the server's FIN arrives in full, then EOF
        self.tunnel()
        for host in (self.t4, self.t6):
            for n in (1, 100000, 8 * M):
                with self.subTest(host=host, n=n):
                    tok = client.new_token()
                    s = self.script(tok, ["send:%d" % n], host)
                    try:
                        data, how = client.recv_all(s)
                    finally:
                        s.close()
                    self.assertEqual(how, "eof")
                    self.assertEqual(client.digest(data),
                                     client.digest(client.pattern(tok, n)))

    def test_server_half_close_then_upload(self):
        # server -> client is closed first, client -> server goes on
        self.tunnel()
        for host in (self.t4, self.t6):
            with self.subTest(host=host):
                tok = client.new_token()
                s = self.script(tok, ["send:1000", "shutwr", "read"], host)
                try:
                    data, how = client.recv_all(s)
                    self.assertEqual((len(data), how), (1000, "eof"))
                    up = client.pattern(tok + 1, 16 * M)
                    s.sendall(up)
                    s.shutdown(socket.SHUT_WR)
                    self.assertEqual(client.recv_all(s), (b"", "eof"))
                finally:
                    s.close()
                self.assertEqual(self.result(tok), client.digest(up))

    def test_client_half_close_then_large_response(self):
        # client -> server is closed first, a large reply still arrives
        self.tunnel()
        for host in (self.t4, self.t6):
            with self.subTest(host=host):
                tok = client.new_token()
                s = self.script(tok, ["read", "send:%d" % (16 * M)], host)
                try:
                    up = client.pattern(tok + 1, 1 * M)
                    s.sendall(up)
                    s.shutdown(socket.SHUT_WR)
                    data, how = client.recv_all(s)
                finally:
                    s.close()
                self.assertEqual(how, "eof")
                self.assertEqual(client.digest(data),
                                 client.digest(client.pattern(tok, 16 * M)))
                self.assertEqual(self.result(tok), client.digest(up))

    # --- both sides closed while data is still on its way --------------
    def test_both_closed_upload_pending_client_fin_first(self):
        # Client FIN first, then the server's: the tunnel's side of the
        # connection is fully closed (lwIP ERR_CLSD) while the server has
        # not taken the upload yet.  None of it may be lost.
        self.small_buffers()
        tun = self.tunnel()

        def one(n):
            tok = client.new_token()
            s = self.script(tok, ["sleep:1", "shutwr", "sleep:1", "read"],
                            timeout=20.0)
            try:
                s.sendall(client.pattern(tok, n))
                s.shutdown(socket.SHUT_WR)
                client.recv_all(s)
            finally:
                s.close()
            return n, self.result(tok, 20.0), client.digest(
                client.pattern(tok, n))

        bad = [(n, got) for n, got, want in self.parallel(one, SWEEP)
               if got != want]
        self.assertEqual(bad, [], "uploads lost after both sides closed")
        self.assert_alive(tun)

    def test_both_closed_upload_pending_server_fin_first(self):
        # Server FIN first, then the client's (lwIP TIME-WAIT) while the
        # upload is still queued.
        self.small_buffers()
        tun = self.tunnel()

        def one(n):
            tok = client.new_token()
            s = self.script(tok, ["shutwr", "sleep:2", "read"], timeout=20.0)
            try:
                self.assertEqual(client.recv_all(s), (b"", "eof"))
                s.sendall(client.pattern(tok, n))
                s.shutdown(socket.SHUT_WR)
                client.recv_all(s)
            finally:
                s.close()
            return n, self.result(tok, 20.0), client.digest(
                client.pattern(tok, n))

        bad = [(n, got) for n, got, want in self.parallel(one, SWEEP)
               if got != want]
        self.assertEqual(bad, [], "uploads lost after both sides closed")
        self.assert_alive(tun)

    def test_both_closed_download_pending(self):
        # The reply is still queued towards a client that is not reading
        # when both FINs have been sent, in either order.
        self.small_buffers()
        tun = self.tunnel()

        def one(arg):
            n, client_first = arg
            tok = client.new_token()
            s = self.script(tok, ["send:%d" % n, "shutwr", "read"],
                            timeout=20.0)
            try:
                if client_first:
                    s.shutdown(socket.SHUT_WR)
                time.sleep(1.5)
                if not client_first:
                    s.shutdown(socket.SHUT_WR)
                data, how = client.recv_all(s)
            finally:
                s.close()
            ok = (how == "eof" and client.digest(data) ==
                  client.digest(client.pattern(tok, n)))
            return arg, ok, self.result(tok, 20.0)

        args = [(n, f) for n in SWEEP[::2] for f in (True, False)]
        out = self.parallel(one, args)
        self.assertEqual([a for a, ok, _ in out if not ok], [],
                         "replies lost after both sides closed")
        self.assertEqual([a for a, _, r in out if r != EMPTY], [])
        self.assert_alive(tun)

    def test_simultaneous_close(self):
        # both ends send and close at the same time (lwIP CLOSING)
        tun = self.tunnel()

        def one(n):
            tok = client.new_token()
            s = self.script(tok, ["send:%d" % n, "shutwr", "read"])
            try:
                s.sendall(client.pattern(tok, n))
                s.shutdown(socket.SHUT_WR)
                data, how = client.recv_all(s)
            finally:
                s.close()
            want = client.digest(client.pattern(tok, n))
            return (how == "eof" and client.digest(data) == want and
                    self.result(tok) == want)

        sizes = [0, 1, 1000, 100000] * 50
        self.assertTrue(all(self.parallel(one, sizes)))
        self.assert_alive(tun)

    # --- resets ----------------------------------------------------------
    def test_server_reset(self):
        # an RST from the target ends the client's connection, with or
        # without data before it, while the client is still uploading
        tun = self.tunnel()
        for steps in (["send:%d" % M, "rst"], ["rst"], ["readn:1000", "rst"]):
            with self.subTest(steps=steps):
                tok = client.new_token()
                s = self.script(tok, steps)
                up = threading.Thread(target=self._upload, args=(s, 64 * M))
                up.start()
                try:
                    data, how = client.recv_all(s)
                finally:
                    up.join()
                    s.close()
                self.assertIn(how, ("eof", "ConnectionResetError"))
                self.assertLessEqual(len(data), M)
        self.assert_alive(tun)

    @staticmethod
    def _upload(s, n):
        try:
            s.sendall(b"\0" * n)
        except OSError:
            pass

    def test_client_reset_reaches_server(self):
        # an RST from the client closes the upstream connection promptly,
        # whether the server is reading or sending
        tun = self.tunnel()
        for steps in (["read"], ["flood"]):
            with self.subTest(steps=steps):
                tok = client.new_token()
                # one byte each way first: an RST before the upstream
                # connection exists just drops the session, correctly
                s = self.script(tok, ["readn:1", "send:1"] + steps)
                s.sendall(b"x")
                client.recv_exact(s, 1)
                if steps == ["read"]:
                    s.sendall(b"x" * (256 * K))
                else:
                    client.recv_exact(s, 256 * K)
                client.reset(s)
                self.assertNotEqual(self.result(tok, 5.0), "PENDING",
                                    "the server never saw the reset")
        self.assert_alive(tun)

    def test_upstream_lost(self):
        # the SOCKS5 server dies: open sessions end, idle or busy, and the
        # tunnel keeps running
        socks = self.bed.start_socks(port=1081)
        tun = self.tunnel(socks5={"port": 1081})
        idle = client.tcp_connect(self.t4, self.bed.P_ECHO)
        busy = client.tcp_connect(self.t4, self.bed.P_SINK)
        idle.settimeout(10.0)
        busy.settimeout(10.0)
        self.assertTrue(client.tcp_echo(self.t4, self.bed.P_ECHO, 1000))
        up = threading.Thread(target=self._upload, args=(busy, 1 << 30))
        up.start()
        time.sleep(1.5)                   # idle releases its stack
        t0 = time.time()
        socks.stop(signal.SIGKILL)
        try:
            for s in (idle, busy):
                _, how = client.recv_all(s)
                self.assertNotEqual(how, "TimeoutError")
            up.join(10.0)
            self.assertFalse(up.is_alive(), "the upload never failed")
            self.assertLess(time.time() - t0, 10.0)
        finally:
            idle.close()
            busy.close()
        self.assertTrue(tun.proc.alive(), tun.log())
        self.assertTrue(client.tcp_blocked(self.t4, self.bed.P_ECHO, 5.0))

    # --- before the upstream connection is ready --------------------------
    def test_data_and_fin_before_upstream_ready(self):
        # lwIP accepts the connection before the SOCKS5 handshake: data
        # and FIN sent right away (more than a window, too) are kept
        tun = self.tunnel()
        sizes = [0, 1, 1000, 64 * K, 512 * K] * 40
        hosts = [self.t4, self.t6]
        ok = self.parallel(lambda i: client.tcp_upload_digest(
            hosts[i % 2], self.bed.P_DIGEST, sizes[i]), range(len(sizes)))
        self.assertTrue(all(ok))
        self.assert_alive(tun)

    def test_close_before_upstream_ready(self):
        tun = self.tunnel()

        def one(i):
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.settimeout(5.0)
            s.connect((self.t4, self.bed.P_ECHO))
            if i % 3 == 0:
                client.reset(s)
            else:
                if i % 3 == 1:
                    s.sendall(b"x" * 1000)
                s.close()

        self.parallel(one, range(300))
        self.assert_alive(tun)

    # --- protocol shapes ---------------------------------------------------
    def test_server_speaks_first(self):
        self.tunnel()
        for host in (self.t4, self.t6):
            with self.subTest(host=host):
                s = client.tcp_connect(host, self.bed.P_BANNER)
                try:
                    self.assertEqual(client.recv_exact(s, 131072),
                                     client.pattern(8, 131072))
                    s.sendall(b"y" * 1000)
                    self.assertEqual(client.recv_exact(s, 1000), b"y" * 1000)
                finally:
                    s.close()

    def test_empty_connection(self):
        self.tunnel()
        # client closes without sending anything
        s = client.tcp_connect(self.t4, self.bed.P_COUNT)
        try:
            s.shutdown(socket.SHUT_WR)
            self.assertEqual(client.recv_all(s), (b"0\n", "eof"))
        finally:
            s.close()
        # server closes without sending anything
        tok = client.new_token()
        s = self.script(tok, [])
        try:
            self.assertEqual(client.recv_all(s), (b"", "eof"))
        finally:
            s.close()

    # --- flow control ----------------------------------------------------
    def test_slow_client_reader(self):
        # the client stops reading for longer than the idle release: the
        # zero window holds, the tunnel does not spin, nothing is lost
        tun = self.tunnel()
        n = 32 * M
        tok = client.new_token()
        s = self.script(tok, ["send:%d" % n], timeout=20.0)
        try:
            head = client.recv_exact(s, M)
            c0 = self.cpu(tun)
            time.sleep(3.0)
            spent = self.cpu(tun) - c0
            rest, how = client.recv_all(s)
        finally:
            s.close()
        self.assertEqual(how, "eof")
        self.assertEqual(client.digest(head + rest),
                         client.digest(client.pattern(tok, n)))
        self.assertLess(spent, 0.3, "tunnel busy while the client stalls")

    def test_slow_server_reader(self):
        # the server stops reading: the upload waits in the tunnel without
        # spinning and arrives in full
        tun = self.tunnel()
        tok = client.new_token()
        up = client.pattern(tok, 32 * M)
        s = self.script(tok, ["sleep:3", "read"], timeout=20.0)
        try:
            def writer():
                s.sendall(up)
                s.shutdown(socket.SHUT_WR)

            t = threading.Thread(target=writer)
            t.start()
            time.sleep(0.5)
            c0 = self.cpu(tun)
            time.sleep(2.0)
            spent = self.cpu(tun) - c0
            t.join(20.0)
            self.assertEqual(self.result(tok, 20.0), client.digest(up))
        finally:
            s.close()
        self.assertLess(spent, 0.3, "tunnel busy while the server stalls")

    # --- cleanup ---------------------------------------------------------
    def test_no_fd_leak_on_any_close_path(self):
        # every way a session ends gives its upstream socket back
        tun = self.tunnel()
        pid = tun.proc.pid

        def one(i):
            kind = i % 8
            try:
                if kind == 0:
                    client.tcp_echo(self.t4, self.bed.P_ECHO, 10000)
                elif kind == 1:
                    s = client.tcp_connect(self.t4, self.bed.P_SINK)
                    s.sendall(b"x" * 100000)
                    client.reset(s)
                elif kind == 2:
                    s = self.script(client.new_token(), ["send:1000", "rst"])
                    client.recv_all(s)
                    s.close()
                elif kind == 3:
                    client.tcp_upload_digest(self.t4, self.bed.P_DIGEST, 1000)
                elif kind == 4:
                    s = self.script(client.new_token(),
                                    ["send:1000", "shutwr", "read"])
                    client.recv_all(s)
                    s.sendall(b"z" * 1000)
                    s.close()
                elif kind == 5:
                    client.tcp_blocked(self.t4, 7999, 5.0)
                elif kind == 6:
                    s = client.tcp_connect(self.t4, self.bed.P_ECHO)
                    s.close()
                else:
                    s = client.tcp_connect(self.t4, self.bed.P_SOURCE)
                    client.recv_exact(s, 100000)
                    s.close()
            except OSError:
                pass

        self.parallel(one, range(16))           # warm up
        time.sleep(1.0)
        base = self.bed.fd_count(pid)
        self.parallel(one, range(400))
        self.assertTrue(client.wait_for(
            lambda: self.bed.fd_count(pid) <= base, 15.0),
            "fds: %d before, %d after" % (base, self.bed.fd_count(pid)))
        self.assert_alive(tun)

    # --- slow ------------------------------------------------------------
    def test_session_outlives_time_wait(self):
        # lwIP frees a TIME-WAIT connection after 2 MSL (120 s); a session
        # whose upload is still queued then must not touch it and must
        # still deliver the data.  Takes over two minutes: HEVTEST_SLOW=1.
        self.require(os.environ.get("HEVTEST_SLOW"),
                     "slow (130 s), set HEVTEST_SLOW=1")
        self.small_buffers()
        tun = self.tunnel()

        def one(n):
            tok = client.new_token()
            # A segment dropped while the target stalls is retransmitted
            # after a backed-off RTO, up to 120 s after the stall: wait so
            # long, a slow one is not a lost one.
            s = self.script(tok, ["shutwr", "sleep:130", "read"],
                            timeout=400.0)
            # Keep the socket open until the data has arrived: the kernel
            # gives up on the unsent data of a closed socket that faces a
            # zero window for long (tcp_orphan_retries) and resets it.
            try:
                client.recv_all(s)
                s.sendall(client.pattern(tok, n))
                s.shutdown(socket.SHUT_WR)
                client.recv_all(s)
                got = self.result(tok, 400.0)
            except OSError as e:        # the ctrl port is behind the tunnel
                got = "ctrl: %s" % type(e).__name__
            finally:
                s.close()
            return n, got, client.digest(client.pattern(tok, n))

        out = self.parallel(one, SWEEP[:16])
        self.assert_alive(tun)
        self.assertEqual([(n, g) for n, g, w in out if g != w], [])
