"""UDP redirection: UDP-in-UDP and UDP-in-TCP relay modes."""
import concurrent.futures as cf
import os
import socket
import time

from hevtest import client
from hevtest.case import TunnelTestCase

# the relay buffer holds one 1500 byte frame
SIZES = (1, 64, 512, 1400, 1472)


class UdpTest(TunnelTestCase):

    def check_modes(self, mode):
        self.tunnel(socks5={"udp": mode})
        for host in (self.t4, self.t6):
            for size in SIZES:
                with self.subTest(mode=mode, host=host, size=size):
                    p = os.urandom(size)
                    self.assertEqual(
                        client.udp_echo(host, self.bed.P_ECHO, p), p)

    def test_udp_in_udp(self):
        self.check_modes("udp")

    def test_udp_in_tcp(self):
        self.check_modes("tcp")

    def test_many_sockets(self):
        self.tunnel()

        def one(i):
            p = os.urandom(200)
            return client.udp_echo(self.t4 if i % 2 else self.t6,
                                   self.bed.P_ECHO, p) == p

        with cf.ThreadPoolExecutor(32) as ex:
            self.assertTrue(all(ex.map(one, range(128))))

    def test_one_socket_many_packets(self):
        # same source port keeps its association for a series of datagrams
        self.tunnel()
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.settimeout(3)
        try:
            for i in range(50):
                p = b"pkt-%d" % i
                s.sendto(p, (self.t4, self.bed.P_ECHO))
                self.assertEqual(s.recvfrom(2048)[0], p)
        finally:
            s.close()

    def test_burst_without_udp_gso(self):
        self.addCleanup(self.bed.refuse_udp_gso, False)
        self.require(self.bed.refuse_udp_gso(True), "no IPsec support")
        self.tunnel()
        for host in (self.t4, self.t6):
            family = socket.AF_INET6 if ":" in host else socket.AF_INET
            s = socket.socket(family, socket.SOCK_DGRAM)
            s.settimeout(3)
            try:
                for i in range(3):
                    sent = {os.urandom(1200) for _ in range(10)}
                    for p in sent:
                        s.sendto(p, (host, self.bed.P_ECHO))
                    got = set()
                    try:
                        while len(got) < len(sent):
                            got.add(s.recvfrom(2048)[0])
                    except socket.timeout:
                        pass
                    with self.subTest(host=host, burst=i):
                        self.assertEqual(len(got & sent), len(sent))
            finally:
                s.close()

    def test_udp_address_override(self):
        # an explicit (correct) address behaves like the advertised one
        self.tunnel(socks5={"udp-address": self.bed.socks_addr})
        p = os.urandom(300)
        self.assertEqual(client.udp_echo(self.t4, self.bed.P_ECHO, p), p)

    def test_udp_address_override_wrong(self):
        # a wrong relay address must break UDP while TCP keeps working
        self.tunnel(socks5={"udp-address": "10.200.0.77"})
        self.assertIsNone(client.udp_echo(self.t4, self.bed.P_ECHO, b"x", 1.5))
        self.assertTrue(client.tcp_echo(self.t4, self.bed.P_ECHO, 100))

    def test_buffer_options(self):
        self.tunnel(misc={"udp-recv-buffer-size": 65536,
                          "udp-copy-buffer-nums": 4})
        p = os.urandom(1400)
        self.assertEqual(client.udp_echo(self.t4, self.bed.P_ECHO, p), p)

    def udp_sessions(self, mode="udp"):
        # new sessions time out after 1 s, established ones after 60 s
        path = self.bed.tmpfile("tunnel.log")
        self.tunnel(socks5={"udp": mode},
                    misc={"log-file": path, "log-level": "debug",
                          "udp-new-timeout": 1000,
                          "udp-read-write-timeout": 60000})

        def released():
            if not os.path.exists(path):
                return 0
            with open(path, errors="replace") as f:
                return f.read().count("socks5 session udp destruct")
        return released

    def check_new_released(self, mode):
        # one-shot exchanges (e.g. DNS) are released after the new timeout
        released = self.udp_sessions(mode)
        for i in range(8):
            p = os.urandom(64)
            host = self.t4 if i % 2 else self.t6
            self.assertEqual(client.udp_echo(host, self.bed.P_ECHO, p), p)
        self.assertTrue(client.wait_for(lambda: released() >= 8, 5),
                        "released %d of 8" % released())

    def test_new_released_udp_in_udp(self):
        self.check_new_released("udp")

    def test_new_released_udp_in_tcp(self):
        self.check_new_released("tcp")

    def check_resume_after_idle_release(self, mode):
        # an idle session releases its stack after 1 s, it must still relay
        # in both directions afterwards, again after a second release
        self.tunnel(socks5={"udp": mode})
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.settimeout(3)
        try:
            for i in range(3):
                p = os.urandom(1000)
                s.sendto(p, (self.t4, self.bed.P_ECHO))
                self.assertEqual(s.recvfrom(2048)[0], p)
                time.sleep(1.5)
        finally:
            s.close()

    def test_resume_after_idle_release_udp_in_udp(self):
        self.check_resume_after_idle_release("udp")

    def test_resume_after_idle_release_udp_in_tcp(self):
        self.check_resume_after_idle_release("tcp")

    def test_established_kept(self):
        # still active after 2 s with replies: the long timeout applies
        released = self.udp_sessions()
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.settimeout(3)
        try:
            end = time.time() + 2.5
            while time.time() < end:
                s.sendto(b"stream", (self.t4, self.bed.P_ECHO))
                self.assertEqual(s.recvfrom(2048)[0], b"stream")
                time.sleep(0.5)
            time.sleep(2.5)
            self.assertEqual(released(), 0)
            s.sendto(b"again", (self.t4, self.bed.P_ECHO))
            self.assertEqual(s.recvfrom(2048)[0], b"again")
            self.assertEqual(released(), 0)
        finally:
            s.close()
