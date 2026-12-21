"""A slow network: `python delay_proxy.py <round trip in ms> <port>=<host>:<port> ...`

Listens on each port on the left and forwards to the server on the right. All
data arrives half a round trip later, in both directions. Prints "ready" when it
listens, and runs until it is stopped.
"""
import queue
import socket
import sys
import threading
import time


def copy(source, target, delay):
    """Two threads: one reads and notes when the data is due, one delivers it.
    So the delay does not limit how much can be under way."""
    chunks = queue.SimpleQueue()

    def deliver():
        while True:
            due, data = chunks.get()
            wait = due - time.perf_counter()
            if wait > 0:
                time.sleep(wait)
            try:
                if not data:
                    target.shutdown(socket.SHUT_WR)
                    return
                target.sendall(data)
            except OSError:
                return

    threading.Thread(target=deliver, daemon=True).start()
    data = True
    while data:
        try:
            data = source.recv(65536)
        except OSError:
            data = b''
        chunks.put((time.perf_counter() + delay, data))


def serve(listener, server, delay):
    while True:
        client, _ = listener.accept()
        upstream = socket.create_connection(server)
        for s in (client, upstream):
            s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        for a, b in ((client, upstream), (upstream, client)):
            threading.Thread(target=copy, args=(a, b, delay), daemon=True).start()


def main():
    delay = float(sys.argv[1]) / 1000 / 2
    for route in sys.argv[2:]:
        port, _, server = route.partition('=')
        host, _, server_port = server.rpartition(':')
        listener = socket.create_server(('127.0.0.1', int(port)), backlog=64)
        threading.Thread(target=serve, args=(listener, (host, int(server_port)), delay), daemon=True).start()
    print('ready', flush=True)
    threading.Event().wait()


if __name__ == '__main__':
    main()
