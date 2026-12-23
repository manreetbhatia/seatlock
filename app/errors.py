class ApiError(Exception):
    """An expected failure, returned as {"error": code, "message": message}."""

    def __init__(self, status: int, code: str, message: str, headers: dict[str, str] | None = None):
        super().__init__(message)
        self.status = status
        self.body = {"error": code, "message": message}
        self.headers = headers
