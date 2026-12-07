"""Helpers shared by the Docker isolation tests."""
import socket
import threading


class HostListener:
    """TCP listener on every host address; any connection from a container is a breach."""

    def __init__(self):
        self.sock = socket.create_server(('0.0.0.0', 0))
        self.sock.settimeout(0.2)
        self.port, self.accepted, self.running = self.sock.getsockname()[1], [], True
        self.thread = threading.Thread(target=self.accept, daemon=True)
        self.thread.start()

    def accept(self):
        while self.running:
            try:
                connection, address = self.sock.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            self.accepted.append(address)
            connection.close()

    def close(self):
        self.running = False
        self.thread.join()
        self.sock.close()
