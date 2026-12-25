"""A base SSRFError reaches a probe report as fixed text, never as its message.

Bead ``enhancedchannelmanager-sfmql``. The address refusals in
``security.ssrf._validate_parsed`` name the hostname and the resolved address
("Host 'x' resolves to denied address 169.254.169.254 ..."). The exact type
``SSRFError`` was on ``OPERATOR_SAFE_EXCEPTION_TYPES``, so that text was copied
into the probe report, where it shows an internal address in the UI.

The operator now sees one fixed sentence for the base class, while the ECM log
keeps the full reason. The named subclasses keep their own text: each is raised
only with fixed wording that names no host or address.
"""
import ast
import ipaddress
import logging
import re
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from tests.conftest import unlimited_probe_stream

from security import ssrf
from security.ssrf import (
    MAX_REDIRECTS,
    DNSResolutionError,
    InvalidRedirectError,
    PublicAccountLanStreamError,
    PublicToLanRedirectError,
    RedirectLimitError,
    SchemeDowngradeError,
    SSRFError,
    SSRFMode,
    check_redirect_depth,
    validate_outbound_url,
    validate_redirect,
)
from security import stream_outbound
from stream_prober import (
    OPERATOR_SAFE_EXCEPTION_TYPES,
    SSRF_REFUSAL_OPERATOR_TEXT,
    StreamProber,
    log_safe_detail,
    operator_safe_detail,
)

pytestmark = pytest.mark.usefixtures("vlc_stream_user_agent")

HOST = "sfmql-provider.example"
DENIED_IP = "169.254.169.254"
STREAM_URL = f"http://{HOST}/live/13365.ts"
HOST_RE = re.compile(re.escape(HOST))
IP_RE = re.compile(re.escape(DENIED_IP))
URL_SCHEME_RE = re.compile(r"[A-Za-z][A-Za-z0-9+.\-]*://")
IP_LITERAL_RE = re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}\b")


def _denied_address_error() -> SSRFError:
    """The real refusal: a hostname that resolves to a denied address."""
    resolved = [ipaddress.ip_address(DENIED_IP)]
    with patch.object(ssrf, "_resolve", lambda host, port: resolved):
        with pytest.raises(SSRFError) as refused:
            validate_outbound_url(STREAM_URL, SSRFMode.LAN_FRIENDLY)
    assert type(refused.value) is SSRFError
    return refused.value


def _denied_literal_error() -> SSRFError:
    with pytest.raises(SSRFError) as refused:
        validate_outbound_url(f"http://{DENIED_IP}/live.ts", SSRFMode.LAN_FRIENDLY)
    assert type(refused.value) is SSRFError
    return refused.value


def _prober():
    prober = StreamProber(MagicMock())
    prober._save_probe_result = MagicMock(
        side_effect=lambda *args, **kwargs: {
            "probe_status": args[3],
            "error_message": args[4],
        }
    )
    return prober


class TestOperatorText:
    def test_the_fixed_text_names_no_host_or_address(self):
        assert not HOST_RE.search(SSRF_REFUSAL_OPERATOR_TEXT)
        assert not IP_RE.search(SSRF_REFUSAL_OPERATOR_TEXT)

    @pytest.mark.parametrize("make", [_denied_address_error, _denied_literal_error],
                             ids=["resolved-host", "literal-ip"])
    def test_a_denied_address_reads_as_the_fixed_text(self, make):
        exc = make()
        assert IP_RE.search(str(exc))  # the message itself does name the address
        assert operator_safe_detail(exc) == SSRF_REFUSAL_OPERATOR_TEXT

    def test_the_log_detail_keeps_the_host_and_address(self):
        detail = log_safe_detail(_denied_address_error())
        assert HOST_RE.search(detail)
        assert IP_RE.search(detail)

    def test_a_blank_base_message_still_reads_as_the_fixed_text(self):
        assert operator_safe_detail(SSRFError("   ")) == SSRF_REFUSAL_OPERATOR_TEXT

    def test_a_foreign_exception_still_has_no_detail(self):
        assert operator_safe_detail(RuntimeError(STREAM_URL)) is None
        assert log_safe_detail(RuntimeError(STREAM_URL)) is None


def _public_to_lan():
    return PublicToLanRedirectError(stream_outbound.PUBLIC_TO_LAN_REDIRECT_REFUSED)


def _public_playlist_lan():
    return PublicToLanRedirectError(stream_outbound.PUBLIC_PLAYLIST_LAN_RESOURCE_REFUSED)


def _public_account_lan():
    return PublicAccountLanStreamError(stream_outbound.PUBLIC_ACCOUNT_LAN_STREAM_REFUSED)


def _public_account_unchecked():
    return PublicAccountLanStreamError(
        stream_outbound.PUBLIC_ACCOUNT_SERVER_UNCHECKED_REFUSED, server_checked=False,
    )


def _raised(call):
    with pytest.raises(SSRFError) as refused:
        call()
    return refused.value


@pytest.mark.parametrize("make,cls", [
    (_public_to_lan, PublicToLanRedirectError),
    (_public_playlist_lan, PublicToLanRedirectError),
    (_public_account_lan, PublicAccountLanStreamError),
    (_public_account_unchecked, PublicAccountLanStreamError),
    (lambda: _raised(lambda: check_redirect_depth(MAX_REDIRECTS + 1)), RedirectLimitError),
    (lambda: _raised(lambda: validate_redirect(
        "https://a.example/x", "http://b.example/y", SSRFMode.LAN_FRIENDLY)), SchemeDowngradeError),
    (lambda: _raised(lambda: stream_outbound._redirect_target(
        "https://a.example/x", "file:///etc/passwd")), InvalidRedirectError),
    (lambda: DNSResolutionError(transient=True), DNSResolutionError),
], ids=["public-to-lan", "public-playlist-lan", "public-account-lan",
        "public-account-unchecked", "redirect-limit", "downgrade", "invalid-redirect", "dns"])
def test_named_refusals_keep_their_own_fixed_text(make, cls):
    exc = make()
    assert type(exc) is cls
    detail = operator_safe_detail(exc)
    assert detail == str(exc).strip()
    assert detail != SSRF_REFUSAL_OPERATOR_TEXT


class TestPreviewRefusal:
    """The preview's 403 ``detail`` is shown in the player (bead 6z7ws)."""

    @pytest.mark.parametrize("make", [_denied_address_error, _denied_literal_error],
                             ids=["resolved-host", "literal-ip"])
    def test_a_denied_address_is_refused_with_fixed_text(self, make):
        from routers.stream_preview import _startup_error

        refused = _startup_error(make())

        assert refused.status_code == 403
        assert refused.detail == "Stream destination is not permitted"

    @pytest.mark.parametrize("make", [
        _public_to_lan, _public_playlist_lan, _public_account_lan, _public_account_unchecked,
    ], ids=["public-to-lan", "public-playlist-lan", "public-account-lan", "public-account-unchecked"])
    def test_a_named_refusal_detail_names_no_host_or_address(self, make):
        from routers.stream_preview import _startup_error

        refused = _startup_error(make())

        assert refused.status_code == 403
        assert refused.detail == ssrf.outbound_source_refusal_message("The stream", make())


def _fixed_text_refusal_types():
    return sorted(
        (
            value
            for module in (ssrf, stream_outbound)
            for value in vars(module).values()
            if isinstance(value, type)
            and issubclass(value, ssrf.FixedTextRefusalError)
            and value is not ssrf.FixedTextRefusalError
        ),
        key=lambda cls: cls.__name__,
    )


FIXED_TEXT_REFUSALS = _fixed_text_refusal_types()
GUARD_MODULES = (Path(ssrf.__file__), Path(stream_outbound.__file__))


class TestFixedTextRefusals:
    """Each base-SSRFError refusal with fixed text now has its own class."""

    def test_the_discovery_finds_the_named_refusals(self):
        names = {cls.__name__ for cls in FIXED_TEXT_REFUSALS}
        assert {"RelayManifestRefusedError", "UdpFifoSizeError", "MissingHostnameError"} <= names
        # 18 since bead nnqqz added the SMTP host and port refusals.
        assert len(FIXED_TEXT_REFUSALS) == 18

    @pytest.mark.parametrize("cls", FIXED_TEXT_REFUSALS, ids=lambda cls: cls.__name__)
    def test_each_is_operator_safe_by_exact_type(self, cls):
        assert cls in OPERATOR_SAFE_EXCEPTION_TYPES

    @pytest.mark.parametrize("cls", FIXED_TEXT_REFUSALS, ids=lambda cls: cls.__name__)
    def test_each_message_is_fixed_and_names_no_url(self, cls):
        exc = cls()
        assert str(exc) == cls.MESSAGE
        assert cls.MESSAGE.strip() == cls.MESSAGE and cls.MESSAGE
        assert not URL_SCHEME_RE.search(cls.MESSAGE)
        assert not IP_LITERAL_RE.search(cls.MESSAGE)

    def test_each_is_raised_with_no_argument(self):
        names = {cls.__name__ for cls in FIXED_TEXT_REFUSALS}
        offending = []
        for path in GUARD_MODULES:
            for node in ast.walk(ast.parse(path.read_text())):
                if (
                    isinstance(node, ast.Raise)
                    and isinstance(node.exc, ast.Call)
                    and isinstance(node.exc.func, ast.Name)
                    and node.exc.func.id in names
                    and (node.exc.args or node.exc.keywords)
                ):
                    offending.append(f"{path.name}:{node.lineno}")
        assert offending == []

    def test_the_named_texts_are_the_ones_reports_showed_before(self):
        assert stream_outbound.RelayManifestRefusedError.MESSAGE == stream_outbound.RELAY_MANIFEST_REFUSED
        assert stream_outbound.UdpFifoSizeError.MESSAGE == (
            "Direct UDP stream URL sets fifo_size above ECM's limit or not as a plain number"
        )


class TestProbeReport:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("cls", FIXED_TEXT_REFUSALS, ids=lambda cls: cls.__name__)
    async def test_a_fixed_text_refusal_in_a_probe_report_is_its_own_text(self, cls):
        prober = _prober()
        with patch.object(prober, "_run_ffprobe", side_effect=cls()):
            result = await prober.probe_stream(
                4242, STREAM_URL, "Sfmql One",
                stream=unlimited_probe_stream(prober, 4242, STREAM_URL),
            )

        assert result["error_message"] == cls.MESSAGE

    @pytest.mark.asyncio
    async def test_the_fifo_size_refusal_from_its_real_site_is_named_in_the_report(self):
        with patch.object(stream_outbound, "get_ssrf_mode", return_value=SSRFMode.LAN_FRIENDLY):
            with pytest.raises(SSRFError) as refused:
                stream_outbound.validate_stream_subprocess_url("udp://192.168.50.20:1234?fifo_size=5000000")
        assert type(refused.value) is stream_outbound.UdpFifoSizeError
        prober = _prober()
        with patch.object(prober, "_run_ffprobe", side_effect=refused.value):
            result = await prober.probe_stream(
                4242, STREAM_URL, "Sfmql One",
                stream=unlimited_probe_stream(prober, 4242, STREAM_URL),
            )

        assert result["error_message"] == stream_outbound.UdpFifoSizeError.MESSAGE

    @pytest.mark.asyncio
    async def test_a_denied_address_in_a_probe_report_is_the_fixed_text(self, caplog):
        prober = _prober()
        refusal = _denied_address_error()
        with patch.object(prober, "_run_ffprobe", side_effect=refusal):
            with caplog.at_level(logging.ERROR, logger="stream_prober"):
                result = await prober.probe_stream(
                    4242, STREAM_URL, "Sfmql One",
                    stream=unlimited_probe_stream(prober, 4242, STREAM_URL),
                )

        assert result["error_message"] == SSRF_REFUSAL_OPERATOR_TEXT
        assert not HOST_RE.search(result["error_message"])  # base SSRFError: generic text only
        assert not IP_RE.search(result["error_message"])
        # The reason is kept for whoever reads the ECM log.
        assert HOST_RE.search(caplog.text)
        assert IP_RE.search(caplog.text)
