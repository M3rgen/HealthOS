"""Delivery and ingress error types shared by host ports and the isolated worker."""


class SendError(ValueError):
    """A fixed diagnostic without URLs, body, headers or plugin exception text."""


class IngressError(ValueError):
    def __init__(self, status: int, code: str):
        super().__init__(code)
        self.status_code = status
