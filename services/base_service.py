"""
base_service.py
---------------
Foundational base class for all services in this repository.

Every service MUST extend BaseService and call super().__init__(db_session, config)
in its own __init__.  This guarantees:

  1. A StructuredLogger is attached at self.logger
  2. The service is registered in SERVICE_REGISTRY for health-check discovery
  3. A consistent _wrap_error helper is available to raise ServiceException

Usage example
-------------
    class MyService(BaseService):
        def __init__(self, db_session, config):
            super().__init__(db_session, config)

        def do_thing(self, item_id: str) -> dict:
            try:
                self.logger.info("Doing thing", item_id=item_id)
                ...
            except ServiceException:
                raise
            except Exception as e:
                self.logger.error("Unexpected error", item_id=item_id, error=str(e))
                raise self._wrap_error("INTERNAL_ERROR", "Unexpected failure", {"original": str(e)})
"""

from __future__ import annotations

import logging
import traceback
from dataclasses import dataclass, field
from functools import wraps
from typing import Any, Callable, Dict, Optional, Type


# ---------------------------------------------------------------------------
# Structured logger
# ---------------------------------------------------------------------------

class StructuredLogger:
    """Thin wrapper around stdlib logging that accepts keyword context."""

    def __init__(self, name: str) -> None:
        self._logger = logging.getLogger(name)

    # ------------------------------------------------------------------
    # Public helpers
    # ------------------------------------------------------------------

    def info(self, msg: str, **kwargs: Any) -> None:
        self._logger.info(msg, extra=kwargs)

    def error(self, msg: str, **kwargs: Any) -> None:
        self._logger.error(msg, extra=kwargs)

    def warning(self, msg: str, **kwargs: Any) -> None:
        self._logger.warning(msg, extra=kwargs)

    def debug(self, msg: str, **kwargs: Any) -> None:
        self._logger.debug(msg, extra=kwargs)

    def critical(self, msg: str, **kwargs: Any) -> None:
        self._logger.critical(msg, extra=kwargs)

    def exception(self, msg: str, **kwargs: Any) -> None:
        self._logger.exception(msg, extra=kwargs)


# ---------------------------------------------------------------------------
# Error model
# ---------------------------------------------------------------------------

@dataclass
class ServiceError:
    """Structured error payload carried by ServiceException."""

    code: str
    message: str
    details: Dict[str, Any] = field(default_factory=dict)
    http_status: int = 500

    def to_dict(self) -> Dict[str, Any]:
        return {
            "code": self.code,
            "message": self.message,
            "details": self.details,
            "http_status": self.http_status,
        }


class ServiceException(Exception):
    """Single exception type raised by all services in this repo."""

    def __init__(self, error: ServiceError) -> None:
        super().__init__(error.message)
        self.error = error

    def __repr__(self) -> str:
        return (
            f"ServiceException(code={self.error.code!r}, "
            f"message={self.error.message!r}, "
            f"http_status={self.error.http_status})"
        )


# ---------------------------------------------------------------------------
# Global service registry
# ---------------------------------------------------------------------------

SERVICE_REGISTRY: Dict[str, "BaseService"] = {}
"""Maps class name -> live instance for every BaseService that has been instantiated."""


def get_service(name: str) -> Optional["BaseService"]:
    """Retrieve a registered service by class name, or None if not found."""
    return SERVICE_REGISTRY.get(name)


def registered_services() -> Dict[str, "BaseService"]:
    """Return a shallow copy of the registry."""
    return dict(SERVICE_REGISTRY)


# ---------------------------------------------------------------------------
# Decorator helpers
# ---------------------------------------------------------------------------

def handle_service_errors(
    error_code: str = "OPERATION_FAILED",
    http_status: int = 500,
) -> Callable:
    """
    Class-method decorator that converts unexpected exceptions into
    ServiceException so the caller always sees a consistent error type.

    ServiceException is re-raised unchanged (prevents double-wrapping).
    """
    def decorator(func: Callable) -> Callable:
        @wraps(func)
        def wrapper(self: "BaseService", *args: Any, **kwargs: Any) -> Any:
            try:
                return func(self, *args, **kwargs)
            except ServiceException:
                raise
            except Exception as exc:
                tb = traceback.format_exc()
                self.logger.error(
                    f"Unhandled exception in {func.__name__}",
                    error=str(exc),
                    traceback=tb,
                )
                raise self._wrap_error(
                    error_code,
                    str(exc),
                    {"traceback": tb},
                    http_status,
                )
        return wrapper
    return decorator


# ---------------------------------------------------------------------------
# BaseService
# ---------------------------------------------------------------------------

class BaseService:
    """
    Abstract base that every service in this repository must extend.

    Subclass responsibilities
    -------------------------
    * Call ``super().__init__(db_session, config)`` as the very first line of
      your own ``__init__``.
    * Use ``self.logger`` (a StructuredLogger) for all log output — never
      ``print()``.
    * Raise ``self._wrap_error(...)`` (which returns a ServiceException) for
      all application-level errors.
    * Re-raise ``ServiceException`` directly inside try/except blocks so it
      isn't swallowed by a bare ``except Exception`` clause.
    """

    # ------------------------------------------------------------------
    # Construction
    # ------------------------------------------------------------------

    def __init__(self, db_session: Any, config: Dict[str, Any]) -> None:
        """
        Parameters
        ----------
        db_session:
            Any database session / connection object (SQLAlchemy Session,
            Motor AsyncIOMotorClient, etc.)
        config:
            Service-specific configuration dictionary (timeouts, feature
            flags, external endpoint URLs, etc.)
        """
        self.db = db_session
        self.config = config
        self.logger = StructuredLogger(self.__class__.__name__)
        SERVICE_REGISTRY[self.__class__.__name__] = self
        self.logger.debug(
            f"{self.__class__.__name__} initialised and registered",
            db_connected=self.db is not None,
        )

    # ------------------------------------------------------------------
    # Error helpers
    # ------------------------------------------------------------------

    def _wrap_error(
        self,
        code: str,
        message: str,
        details: Optional[Dict[str, Any]] = None,
        http_status: int = 500,
    ) -> ServiceException:
        """
        Build and return a ServiceException.  The caller is responsible for
        raising it.

        Parameters
        ----------
        code:
            Machine-readable error code (e.g. ``"USER_NOT_FOUND"``).
        message:
            Human-readable description of the error.
        details:
            Optional dict with extra context (original exception text, field
            names, etc.).
        http_status:
            HTTP status code that a web layer should use when surfacing this
            error (defaults to 500).

        Returns
        -------
        ServiceException
            Ready to be raised by the caller.
        """
        error = ServiceError(
            code=code,
            message=message,
            details=details or {},
            http_status=http_status,
        )
        return ServiceException(error)

    def _not_found_error(self, resource: str, identifier: Any) -> ServiceException:
        """Convenience shortcut for 404-style errors."""
        return self._wrap_error(
            f"{resource.upper()}_NOT_FOUND",
            f"{resource} '{identifier}' not found",
            {"resource": resource, "identifier": str(identifier)},
            http_status=404,
        )

    def _validation_error(self, message: str, fields: Optional[Dict[str, str]] = None) -> ServiceException:
        """Convenience shortcut for 422-style validation errors."""
        return self._wrap_error(
            "VALIDATION_ERROR",
            message,
            {"fields": fields or {}},
            http_status=422,
        )

    def _permission_error(self, message: str = "Permission denied") -> ServiceException:
        """Convenience shortcut for 403-style errors."""
        return self._wrap_error("PERMISSION_DENIED", message, {}, http_status=403)

    # ------------------------------------------------------------------
    # Health / introspection
    # ------------------------------------------------------------------

    def health_check(self) -> Dict[str, Any]:
        """
        Return a basic health snapshot for this service.

        Override in subclasses to add custom checks (e.g. ping Redis,
        verify ML model is loaded, etc.).
        """
        return {
            "service": self.__class__.__name__,
            "status": "healthy",
            "db_connected": self.db is not None,
        }

    def get_config_value(self, key: str, default: Any = None) -> Any:
        """Safe config accessor with optional default."""
        return self.config.get(key, default)

    # ------------------------------------------------------------------
    # Dunder helpers
    # ------------------------------------------------------------------

    def __repr__(self) -> str:
        return (
            f"<{self.__class__.__name__} "
            f"db={type(self.db).__name__!r}>"
        )
