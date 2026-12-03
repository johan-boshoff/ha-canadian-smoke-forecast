"""Stable error categories; messages never contain URLs or response bodies."""
class GeoMetError(Exception):
    code = "geomet_error"

class NetworkError(GeoMetError):
    code = "network_error"

class InvalidResponse(GeoMetError):
    code = "invalid_response"

class Unavailable(GeoMetError):
    code = "unavailable"

class MissingData(GeoMetError):
    code = "missing_data"

class ServiceError(GeoMetError):
    code = "service_error"

class BudgetExceeded(GeoMetError):
    code = "budget_exhausted"

class RateLimited(GeoMetError):
    code = "rate_limited"

    def __init__(self, retry_at):
        self.retry_at = retry_at
        super().__init__("Upstream cooldown is active")
