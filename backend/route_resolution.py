"""Resolve a request path to its registered FastAPI route template.

Up to fastapi 0.136, ``include_router`` copied every included route into the
application's own route list, with the include prefix already applied, so a
flat scan of ``app.routes`` saw every endpoint under its full path. From
0.137 the top level holds one wrapper per ``include_router`` call instead; a
flat scan sees only the routes registered on the app itself. fastapi 0.137.2
added ``iter_route_contexts`` to walk that tree: it yields one context per
endpoint, in routing order, whose ``path``, ``path_regex``, ``methods``,
``dependant`` and other route attributes carry the composed include prefix
and include-level dependencies, exactly as the flattened copies did.

Everything here walks ``iter_route_contexts`` when fastapi provides it, and
the flat list otherwise, so callers behave identically on both sides of the
change. fastapi 0.137.0 and 0.137.1 have neither shape and are unsupported:
on them resolution finds nothing, which the MCP gate treats as DENY.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from typing import Any, Optional

from fastapi.routing import APIRoute

try:
    from fastapi.routing import iter_route_contexts as _iter_route_contexts
except ImportError:  # fastapi <= 0.136: included routers are already flat.
    _iter_route_contexts = None


def iter_routes(routes: Iterable[Any]) -> Iterator[Any]:
    """Yield every route in routing order, included routers expanded.

    On fastapi 0.137.2+ the items are ``RouteContext`` objects, which forward
    route attributes to the effective (prefixed) route; on 0.136 they are the
    routes themselves.
    """
    if _iter_route_contexts is None:
        yield from routes
    else:
        yield from _iter_route_contexts(list(routes))


def iter_api_routes(routes: Iterable[Any]) -> Iterator[Any]:
    """Yield the FastAPI endpoints among :func:`iter_routes`.

    The replacement for ``isinstance(route, APIRoute)`` over ``app.routes``:
    a ``RouteContext`` is not an ``APIRoute`` itself, but wraps one.
    """
    for route in iter_routes(routes):
        if isinstance(getattr(route, "original_route", route), APIRoute):
            yield route


def resolve_route(routes: Iterable[Any], method: str, path: str) -> Optional[Any]:
    """Return the first route matching ``method`` and ``path``.

    ``path`` must match the route's whole regex, and ``method`` must be one of
    the route's methods; mounts and other method-less routes never match.
    First match wins, in the order routing tries them. ``None`` when nothing
    matches.
    """
    for route in iter_routes(routes):
        path_regex = getattr(route, "path_regex", None)
        methods = getattr(route, "methods", None) or set()
        if method in methods and path_regex is not None and path_regex.fullmatch(path):
            return route
    return None


def resolve_route_template(
    routes: Iterable[Any], method: str, path: str
) -> Optional[str]:
    """Return the template of :func:`resolve_route`'s match, or ``None``."""
    route = resolve_route(routes, method, path)
    return None if route is None else route.path
