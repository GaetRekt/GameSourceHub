"""Owned loopback CONNECT proxy: DNS is resolved once and pinned to a public IP.

Only browser TLS traffic on port 443 is accepted. No LAN, HTTP downgrade, proxy
credentials, forwarding configuration or persisted traffic is involved.
"""
import ipaddress
import select
import socket
import socketserver
import threading
import time

MAX_CONNECTIONS=24
MAX_TUNNEL_BYTES=16*1024**2

def public_addresses(host):
    if (not host or len(host)>253 or any(ord(c)<33 for c in host)
            or host.endswith('.') or host.casefold()=='localhost'):raise ValueError('network_target_rejected')
    infos=socket.getaddrinfo(host,443,type=socket.SOCK_STREAM,proto=socket.IPPROTO_TCP)
    if not infos:raise ValueError('network_dns_unavailable')
    for info in infos:
        ip=ipaddress.ip_address(info[4][0])
        if not ip.is_global or ip.is_multicast or getattr(ip,"ipv4_mapped",None):raise ValueError('network_target_rejected')
    return sorted(dict.fromkeys((i[0],i[4]) for i in infos),key=lambda row:row[0]!=socket.AF_INET)

class _Server(socketserver.ThreadingTCPServer):
    daemon_threads=True
    block_on_close=False
    allow_reuse_address=False

class PublicBrowserProxy:
    def __init__(self):
        self.closed=threading.Event();self.lock=threading.Lock();self.connections=set()
        self.slots=threading.BoundedSemaphore(MAX_CONNECTIONS)
        owner=self
        class Handler(socketserver.BaseRequestHandler):
            def handle(self):owner.handle(self.request)
        self.server=_Server(('127.0.0.1',0),Handler)
        self.thread=threading.Thread(target=self.server.serve_forever,kwargs={'poll_interval':.1},daemon=True)
        self.thread.start()
    @property
    def address(self):return 'http://127.0.0.1:'+str(self.server.server_address[1])
    def handle(self,client):
        if self.closed.is_set() or not self.slots.acquire(blocking=False):return
        remote=None
        with self.lock:self.connections.add(client)
        try:
            client.settimeout(3);header=bytearray()
            while not header.endswith(b'\r\n\r\n'):
                part=client.recv(1)
                if not part or len(header)>=8192:return
                header.extend(part)
            first=header.split(b'\r\n',1)[0].decode('ascii').split(' ')
            if len(first)!=3 or first[0]!='CONNECT' or first[2] not in ('HTTP/1.1','HTTP/1.0'):return
            host,sep,port=first[1].rpartition(':')
            if not sep or port!='443' or ':' in host or '[' in host or '/' in host or '@' in host:return
            addresses=public_addresses(host)
            # Prefer IPv4 where IPv6 routing is absent, then try a bounded
            # fallback set. Every address was validated; none is resolved again.
            connect_deadline=time.monotonic()+5
            for family,address in addresses[:4]:
                remote=socket.socket(family,socket.SOCK_STREAM)
                remote.settimeout(max(.1,min(2,connect_deadline-time.monotonic())))
                try:remote.connect(address);break
                except OSError:
                    remote.close();remote=None
                    if time.monotonic()>=connect_deadline:break
            if remote is None:return
            with self.lock:self.connections.add(remote)
            client.sendall(b'HTTP/1.1 200 Connection Established\r\n\r\n')
            client.setblocking(False);remote.setblocking(False)
            count=0;deadline=time.monotonic()+180
            while not self.closed.is_set() and time.monotonic()<deadline:
                readable,_,_=select.select([client,remote],[],[],.2)
                for source in readable:
                    chunk=source.recv(32768)
                    if not chunk:return
                    count+=len(chunk)
                    if count>MAX_TUNNEL_BYTES:return
                    target=remote if source is client else client
                    target.settimeout(2);target.sendall(chunk);target.setblocking(False)
        except (OSError,ValueError,UnicodeError):pass
        finally:
            with self.lock:
                self.connections.discard(client)
                if remote:self.connections.discard(remote)
            if remote:remote.close()
            self.slots.release()
    def close(self):
        if self.closed.is_set():return
        self.closed.set()
        with self.lock:
            for sock in list(self.connections):
                try:sock.shutdown(socket.SHUT_RDWR);sock.close()
                except OSError:pass
        self.server.shutdown();self.server.server_close();self.thread.join(timeout=1)
