"""Small RESP2 client for private-file administration and acceptance; no third-party dependency."""

import socket

from state import SetupError, require


class RedisError(SetupError):
    def __init__(self, reply):
        # Server messages can include command arguments or values. Expose only a bounded code.
        code = reply.split(b" ", 1)[0].decode("ascii", errors="replace")
        self.code = code if code in ("NOAUTH", "WRONGPASS", "NOPERM", "ERR") else "REDIS_ERROR"
        super().__init__("Redis command failed (" + self.code + ")")


class RedisClient:
    def __init__(self, host, port, username=None, password=None):
        self.connection = socket.create_connection((host, int(port)), timeout=3)
        self.stream = self.connection.makefile("rb")
        try:
            if username is not None:
                self.command("AUTH", username, password)
        except BaseException:
            self.close()
            raise

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def close(self):
        self.stream.close()
        self.connection.close()

    def command(self, *arguments):
        parts = [argument if isinstance(argument, bytes) else str(argument).encode() for argument in arguments]
        request = b"*" + str(len(parts)).encode() + b"\r\n"
        request += b"".join(b"$" + str(len(part)).encode() + b"\r\n" + part + b"\r\n" for part in parts)
        self.connection.sendall(request)
        return self.read()

    def read(self):
        line = self.stream.readline(65536)
        require(line.endswith(b"\r\n"), "Invalid or truncated Redis response")
        kind, value = line[:1], line[1:-2]
        if kind == b"-":
            raise RedisError(value)
        if kind == b"+":
            return value.decode()
        if kind == b":":
            return int(value)
        if kind in (b"$", b"*"):
            length = int(value)
            if length == -1:
                return None
            require(0 <= length <= 16 * 1024 * 1024, "Redis response exceeds local tool limits")
            if kind == b"*":
                require(length <= 100000, "Redis response has too many elements")
                return [self.read() for _ in range(length)]
            data = self.stream.read(length + 2)
            require(len(data) == length + 2 and data.endswith(b"\r\n"), "Truncated Redis value")
            return data[:-2].decode()
        raise SetupError("Unsupported Redis response type")
