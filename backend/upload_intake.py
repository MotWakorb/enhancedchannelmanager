"""Read an upload only after the route's authorization has run (bead 73cht).

FastAPI parses a route's body BEFORE it solves the route's dependencies, if
the route declares a body parameter (``File``, ``Form``, ``Body``). On a
multipart route Starlette then writes every file part to a
``SpooledTemporaryFile`` in ``tempfile.gettempdir()`` before
``RequireAdminIfEnabled`` or any other dependency has run, so a caller the
route would refuse still fills the temp volume first. This holds on the pinned
FastAPI 0.168.0 (``fastapi/routing.py``: ``await request.form()`` at line 475,
``solve_dependencies`` at line 535) and on 0.136.1 (lines 406 and 457); both
read the body only ``if body_field``.

So no upload route declares a body parameter. Its dependencies run first and
see no body, and the handler reads the body itself, through one of two
helpers here:

* :func:`upload_form` checks the temp volume has room for the declared
  ``Content-Length`` and then lets Starlette parse the form as before. For
  routes that need an ``UploadFile``.
* :func:`stream_multipart` parses the body as it arrives and hands one file
  part's bytes to the caller, so they can be written straight to their final
  place. The restore routes use it, so a restore upload never touches the temp
  volume and is written once.

``request_body_limit.RequestBodyLimitMiddleware`` still bounds every body, and
:func:`multipart_openapi` puts the multipart body back in the OpenAPI schema
that dropping the parameters removed.

``tests/security/test_73cht_upload_auth_before_body.py`` fails if a route
declares a ``File`` or ``Form`` parameter again.
"""

from __future__ import annotations

import logging
import tempfile
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import AsyncIterator, Callable, Mapping, Optional

from fastapi import HTTPException, Request
from fastapi.exceptions import RequestValidationError
from python_multipart.exceptions import FormParserError
from python_multipart.multipart import MultipartParser, parse_options_header
from starlette.datastructures import FormData, UploadFile
from starlette.formparsers import MultiPartParser as _StarletteMultiPartParser

logger = logging.getLogger(__name__)

# FastAPI's own text for a body it cannot parse, so a malformed upload is
# answered the same way it was when FastAPI parsed it.
PARSE_ERROR_DETAIL = "There was an error parsing the body"

# Parts (files and fields) one upload may carry. The widest route, TLS, sends
# three files; the restore-yaml route sends one file and one field.
DEFAULT_MAX_PARTS = 8

# A text field the streaming parser keeps in memory. Starlette's default
# ``max_part_size`` for non-file fields is the same 1 MiB.
DEFAULT_TEXT_FIELD_BYTES = 1024 * 1024


def declared_content_length(request: Request) -> Optional[int]:
    """The request's ``Content-Length``, or ``None`` if absent or unusable."""
    raw = request.headers.get("content-length")
    if raw is None:
        return None
    try:
        value = int(raw)
    except ValueError:
        return None
    return value if value >= 0 else None


def _missing(name: str) -> RequestValidationError:
    """The 422 FastAPI answered with when a required part was absent."""
    return RequestValidationError(
        [{"type": "missing", "loc": ("body", name), "msg": "Field required", "input": None}]
    )


def _wrong_kind(name: str, expected: str) -> RequestValidationError:
    return RequestValidationError(
        [{
            "type": "value_error",
            "loc": ("body", name),
            "msg": "Value error, expected %s" % expected,
            "input": None,
            "ctx": {"error": "expected %s" % expected},
        }]
    )


def require_temp_room(request: Request) -> None:
    """Refuse with 507 if the temp volume cannot hold the declared body.

    Starlette keeps a file part in memory up to its spool size (1 MiB) and
    writes the rest to ``tempfile.gettempdir()``, so a body at or under that
    needs no room there. A body without ``Content-Length`` cannot be checked
    up front; the route's body limit still bounds it.
    """
    declared = declared_content_length(request)
    if declared is None or declared <= _StarletteMultiPartParser.spool_max_size:
        return
    # Imported here: routers.backup imports this module.
    from routers.backup import BackupInsufficientSpaceError, _require_free_space

    try:
        _require_free_space(
            [(Path(tempfile.gettempdir()), declared, "the upload's temporary copy")],
            operation="upload",
        )
    except BackupInsufficientSpaceError as exc:
        raise HTTPException(status_code=507, detail=str(exc))  # local-exception-text: BackupInsufficientSpaceError is fixed text (volume path and MB figures)


@asynccontextmanager
async def upload_form(
    request: Request, *, max_files: int, max_fields: int = DEFAULT_MAX_PARTS
) -> AsyncIterator[FormData]:
    """Parse the multipart body, after a free-space check, and close it on exit.

    Call only from the handler, which runs after the route's dependencies.
    """
    require_temp_room(request)
    form = await request.form(max_files=max_files, max_fields=max_fields)
    try:
        yield form
    finally:
        await form.close()


def form_file(form: FormData, name: str, *, required: bool = True) -> Optional[UploadFile]:
    """The uploaded file in part ``name``; 422 if it is required and absent."""
    value = form.get(name)
    if isinstance(value, UploadFile):
        return value
    if value is None or (value == "" and not required):
        if required:
            raise _missing(name)
        return None
    raise _wrong_kind(name, "an uploaded file")


def form_text(form: FormData, name: str, *, required: bool = True) -> Optional[str]:
    """The text field ``name``; 422 if it is required and absent."""
    value = form.get(name)
    if value is None:
        if required:
            raise _missing(name)
        return None
    if not isinstance(value, str):
        raise _wrong_kind(name, "a text field")
    return value


@dataclass
class StreamedUpload:
    """What :func:`stream_multipart` saw besides the file's bytes."""

    filename: Optional[str] = None
    content_type: Optional[str] = None
    fields: dict[str, str] = field(default_factory=dict)


def _decode(raw: bytes) -> str:
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("latin-1")


async def stream_multipart(
    request: Request,
    *,
    file_field: str,
    on_file_data: Callable[[bytes], None],
    text_fields: Mapping[str, int] = {},
    max_parts: int = DEFAULT_MAX_PARTS,
) -> StreamedUpload:
    """Parse a multipart body as it arrives; hand ``file_field``'s bytes on.

    ``on_file_data`` gets the file part's bytes in arrival order and may raise
    to stop the upload; the exception propagates. A body that ends before its
    closing boundary is refused with 400, so a truncated file is never
    returned as complete. Text fields named in
    ``text_fields`` are kept, each up to its byte limit (413 past it). Other
    parts are read and dropped. A second ``file_field`` file part is refused
    with 400. No file part at all is the 422 FastAPI answered with.

    Errors raised while reading the body (the body limit's 413, a client
    disconnect, cancellation) propagate unchanged; the caller removes what it
    wrote.
    """
    content_type, params = parse_options_header(request.headers.get("content-type", ""))
    if content_type != b"multipart/form-data":
        raise _missing(file_field)
    boundary = params.get(b"boundary")
    if not boundary:
        raise HTTPException(status_code=400, detail=PARSE_ERROR_DETAIL)

    result = StreamedUpload()
    state = {
        "parts": 0,
        "kind": None,  # "file", "text" or "skip"
        "name": "",
        "header_name": b"",
        "header_value": b"",
        "disposition": b"",
        "part_type": b"",
        "text": bytearray(),
        "file_seen": False,
        "ended": False,
    }

    def on_part_begin():
        state.update(kind=None, name="", disposition=b"", part_type=b"", text=bytearray())

    def on_header_field(data, start, end):
        state["header_name"] += data[start:end]

    def on_header_value(data, start, end):
        state["header_value"] += data[start:end]

    def on_header_end():
        name = state["header_name"].lower()
        if name == b"content-disposition":
            state["disposition"] = state["header_value"]
        elif name == b"content-type":
            state["part_type"] = state["header_value"]
        state["header_name"] = b""
        state["header_value"] = b""

    def on_headers_finished():
        state["parts"] += 1
        if state["parts"] > max_parts:
            raise HTTPException(status_code=400, detail="Too many form parts")
        _, options = parse_options_header(state["disposition"])
        if b"name" not in options:
            raise HTTPException(status_code=400, detail=PARSE_ERROR_DETAIL)
        name = _decode(options[b"name"])
        state["name"] = name
        if name == file_field and b"filename" in options:
            if state["file_seen"]:
                raise HTTPException(status_code=400, detail="Only one %s may be uploaded" % name)
            state["file_seen"] = True
            state["kind"] = "file"
            result.filename = _decode(options[b"filename"])
            result.content_type = _decode(state["part_type"]) or None
        elif name in text_fields and b"filename" not in options:
            state["kind"] = "text"
        else:
            state["kind"] = "skip"

    def on_part_data(data, start, end):
        kind = state["kind"]
        if kind == "file":
            on_file_data(bytes(data[start:end]))
        elif kind == "text":
            state["text"] += data[start:end]
            if len(state["text"]) > text_fields[state["name"]]:
                raise HTTPException(
                    status_code=413, detail="Form field %s is too large" % state["name"]
                )

    def on_part_end():
        if state["kind"] == "text":
            result.fields[state["name"]] = _decode(bytes(state["text"]))
        state["kind"] = None

    def on_end():
        state["ended"] = True

    parser = MultipartParser(
        boundary,
        {
            "on_part_begin": on_part_begin,
            "on_part_data": on_part_data,
            "on_part_end": on_part_end,
            "on_header_field": on_header_field,
            "on_header_value": on_header_value,
            "on_header_end": on_header_end,
            "on_headers_finished": on_headers_finished,
            "on_end": on_end,
        },
    )
    try:
        async for chunk in request.stream():
            if chunk:
                parser.write(chunk)
        parser.finalize()
    except FormParserError as exc:
        logger.warning("[UPLOAD] Refused %s: malformed multipart body", request.url.path)
        raise HTTPException(status_code=400, detail=PARSE_ERROR_DETAIL) from exc

    if not state["file_seen"]:
        raise _missing(file_field)
    if not state["ended"]:
        # The body stopped before the closing boundary: the file is truncated.
        logger.warning("[UPLOAD] Refused %s: multipart body ended early", request.url.path)
        raise HTTPException(status_code=400, detail=PARSE_ERROR_DETAIL)
    return result


def multipart_openapi(
    files: Mapping[str, bool],
    fields: Mapping[str, tuple[bool, str]] = {},
    *,
    title: str = "Upload",
) -> dict:
    """``openapi_extra`` describing the multipart body a handler reads itself.

    ``files`` maps a part name to whether it is required; ``fields`` maps a
    text field to ``(required, description)``.
    """
    properties: dict = {name: {"type": "string", "format": "binary"} for name in files}
    for name, (_, description) in fields.items():
        properties[name] = {"type": "string", "description": description}
    required = [name for name, needed in files.items() if needed]
    required += [name for name, (needed, _) in fields.items() if needed]
    schema: dict = {"type": "object", "title": title, "properties": properties}
    if required:
        schema["required"] = required
    return {
        "requestBody": {
            "required": True,
            "content": {"multipart/form-data": {"schema": schema}},
        }
    }
