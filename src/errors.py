"""Exception hierarchy. The CLI catches WebscopeError and prints it without a traceback."""

from __future__ import annotations


class WebscopeError(Exception):
    """Base class for every expected, user-facing error."""


class ValidationError(WebscopeError, ValueError):
    """A value failed validation before it could be written to the db."""


class InvalidURL(ValidationError):
    """A url could not be parsed or normalized."""


class NotFound(WebscopeError, LookupError):
    """A website/page/resource that was referenced does not exist."""


class AlreadyExists(WebscopeError):
    """A unique constraint (name, root_url, ...) would be violated."""


class ConfigError(WebscopeError):
    """Bad config file / env var / flag value."""


class CrawlError(WebscopeError):
    """katana could not be run or failed."""
