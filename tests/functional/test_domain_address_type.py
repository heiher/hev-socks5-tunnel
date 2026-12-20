"""socks5.domain-address-type: the family a socks5.address name resolves to.

The tunnel runs in a private mount namespace whose /etc/hosts gives the
SOCKS5 server of the bed a name with both an IPv4 and an IPv6 address, and
another name with only the IPv4 one.  Which family was used is read from
the tunnel's established connection to the server.
"""
import os
import subprocess

from hevtest import client
from hevtest.case import TunnelTestCase

DUAL = "socks5.hevtest.invalid"
V4ONLY = "socks5-v4.hevtest.invalid"


class DomainAddressTypeTest(TunnelTestCase):

    def setUp(self):
        super().setUp()
        self.require(self.bed.name == "linux", "needs mount namespaces")
        bed = self.bed
        hosts = bed.tmpfile("hosts")
        with open(hosts, "w") as f:
            f.write("%s %s %s\n%s %s\n" % (bed.socks_addr, DUAL, V4ONLY,
                                           bed.socks_addr6, DUAL))
        nss = bed.tmpfile("nsswitch.conf")
        with open(nss, "w") as f:
            f.write("hosts: files\n")
        wrapper = bed.tmpfile("tunnel.sh")
        with open(wrapper, "w") as f:
            f.write("#!/bin/sh\n"
                    "exec unshare -m sh -c '"
                    "mount --bind \"$1\" /etc/hosts && "
                    "mount --bind \"$2\" /etc/nsswitch.conf && "
                    "shift 2 && exec \"$@\"' sh %s %s %s \"$@\"\n" %
                    (hosts, nss, bed.tunnel_bin))
        os.chmod(wrapper, 0o755)
        real, bed.tunnel_bin = bed.tunnel_bin, wrapper
        self.addCleanup(setattr, bed, "tunnel_bin", real)

    def upstream(self):
        """Peer addresses of the tunnel's connections to the server."""
        r = subprocess.run(
            ["ss", "-Htn", "state", "established",
             "( dport = :%d )" % self.bed.socks_port],
            capture_output=True, text=True, check=True)
        return " ".join(line.split()[-1] for line in r.stdout.splitlines())

    def family(self, tun):
        """Open a session through the tunnel and report the family of its
        upstream connection."""
        s = client.tcp_connect(self.t4, self.bed.P_ECHO)
        try:
            s.sendall(b"x")
            if client.recv_exact(s, 1) != b"x":
                self.fail_with_log(tun, "echo through the tunnel failed")
            peers = self.upstream()
        finally:
            s.close()
        v4 = self.bed.socks_addr in peers
        v6 = self.bed.socks_addr6 in peers
        if v4 == v6:
            self.fail_with_log(tun, "unexpected upstream peers: %r" % peers)
        return "ipv4" if v4 else "ipv6"

    def check(self, atype, mode):
        socks5 = {"address": DUAL, "udp": mode}
        if atype is not None:
            socks5["domain-address-type"] = atype
        tun = self.tunnel(socks5=socks5)
        got = self.family(tun)
        if atype in ("ipv4", "ipv6"):
            self.assertEqual(got, atype)
        for host in (self.t4, self.t6):
            with self.subTest(host=host):
                self.assertTrue(client.tcp_echo(host, self.bed.P_ECHO, 1 << 16),
                                tun.log())
                self.assertEqual(client.udp_echo(host, self.bed.P_ECHO,
                                                 b"ping"), b"ping", tun.log())
        tun.stop()
        return got

    def test_ipv4(self):
        self.check("ipv4", "udp")

    def test_ipv6(self):
        self.check("ipv6", "udp")

    def test_ipv4_udp_in_tcp(self):
        self.check("ipv4", "tcp")

    def test_ipv6_udp_in_tcp(self):
        self.check("ipv6", "tcp")

    def test_unspec(self):
        self.check("unspec", "udp")

    def test_default_is_unspec(self):
        self.assertEqual(self.check(None, "udp"), self.check("unspec", "udp"))

    def test_ipv6_without_ipv6_address(self):
        self.tunnel(socks5={"address": V4ONLY,
                            "domain-address-type": "ipv6"})
        self.assertTrue(client.tcp_blocked(self.t4, self.bed.P_ECHO))

    def test_ipv4_with_ipv4_only_name(self):
        tun = self.tunnel(socks5={"address": V4ONLY,
                                  "domain-address-type": "ipv4"})
        self.assertEqual(self.family(tun), "ipv4")
