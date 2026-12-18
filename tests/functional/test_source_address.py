"""Source address extension: requests and UDP datagrams carry the source.

The socks5d of the bed knows no source address type, so a recording SOCKS5
server runs on the loopback of the client environment and keeps the raw
address bytes of each request, datagram and UDP-in-TCP frame.
"""
import socket
import socketserver
import struct
import subprocess
import threading

from hevtest import client
from hevtest.case import TunnelTestCase

PORT = 1082
DNS = "198.18.0.2"
MAPDNS = {"address": DNS, "port": 53, "network": "100.64.0.0",
          "netmask": "255.192.0.0", "cache-size": 100}
PAYLOAD = b"ping"
# bytes after ATYP: addresses and ports
SIZE = {0x01: 6, 0x04: 18, 0x11: 12, 0x44: 36}


def pack(ep):
    fam = socket.AF_INET6 if ":" in ep[0] else socket.AF_INET
    return socket.inet_pton(fam, ep[0]) + struct.pack("!H", ep[1])


class Handler(socketserver.StreamRequestHandler):

    def handle(self):
        r, w, log = self.rfile, self.wfile, self.server.log
        r.read(r.read(2)[1])
        w.write(b"\x05\x00")
        cmd = r.read(3)[1]
        raw = r.read(1)
        if raw == b"\x03":
            raw += r.read(1)
            raw += r.read(raw[1] + 2)
        else:
            raw += r.read(SIZE[raw[0]])
        bnd = b"\x05\x00\x00\x01" + bytes(6)
        if cmd == 1:
            log.append(raw)
        elif cmd == 3:
            u = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            u.bind(("127.0.0.1", 0))
            bnd = b"\x05\x00\x00\x01" + pack(u.getsockname())

            def relay():
                while True:
                    log.append(u.recvfrom(2048)[0][3:])

            threading.Thread(target=relay, daemon=True).start()
        w.write(bnd)
        while cmd == 5:
            head = r.read(3)
            if len(head) < 3:
                break
            datlen, hdrlen = struct.unpack("!HB", head)
            log.append(r.read(hdrlen - 3) + r.read(datlen))
        r.read()


class Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = daemon_threads = True

    def __init__(self):
        super().__init__(("127.0.0.1", PORT), Handler)
        self.log = []


class SourceAddressTest(TunnelTestCase):

    def setUp(self):
        super().setUp()
        self.srv = Server()
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)

    def probe(self, host, kind):
        """One connection or datagram: its source and the recorded bytes."""
        n = len(self.srv.log)
        if kind == "tcp":
            s = client.tcp_connect(host, self.bed.P_ECHO)
        else:
            fam = socket.AF_INET6 if ":" in host else socket.AF_INET
            s = socket.socket(fam, socket.SOCK_DGRAM)
            s.connect((host, self.bed.P_ECHO))
            s.send(PAYLOAD)
        try:
            self.assertTrue(client.wait_for(lambda: len(self.srv.log) > n),
                            "nothing reached the server")
            return s.getsockname()[:2], self.srv.log[n]
        finally:
            s.close()

    def check(self, source, mode):
        socks5 = {"address": "127.0.0.1", "port": PORT, "udp": mode}
        if source is not None:
            socks5["source-address"] = source
        self.tunnel(socks5=socks5)
        for host in (self.t4, self.t6):
            v6 = ":" in host
            dst = pack((host, self.bed.P_ECHO))
            for kind in ("tcp", "udp"):
                with self.subTest(host=host, kind=kind):
                    src, got = self.probe(host, kind)
                    want = (bytes([0x44 if v6 else 0x11]) + pack(src) + dst
                            if source else bytes([4 if v6 else 1]) + dst)
                    tail = PAYLOAD if kind == "udp" else b""
                    self.assertEqual(got, want + tail)

    def test_on_udp(self):
        self.check(True, "udp")

    def test_on_udp_in_tcp(self):
        self.check(True, "tcp")

    def test_off(self):
        self.check(False, "udp")

    def test_key_absent(self):
        self.check(None, "tcp")

    def test_rejected_with_mapdns(self):
        path = self.write_config(mapdns=MAPDNS, socks5={
            "address": "127.0.0.1", "port": PORT, "source-address": True})
        r = subprocess.run([self.bed.tunnel_bin, path], capture_output=True,
                           text=True, timeout=5)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("source-address", r.stderr)
