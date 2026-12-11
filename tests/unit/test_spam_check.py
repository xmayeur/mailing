"""Unit tests for the pre-send spam check (src/spam_check.py) and its sendMail wiring."""

import subprocess
import sys
from email.mime.image import MIMEImage
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import dns.resolver
import pytest

sys.path.insert(0, str(Path(__file__).parent.parent.parent / "src"))

import sendMail as sm  # noqa: E402
import spam_check as sc  # noqa: E402

# 1x1 transparent GIF
_GIF = b"GIF89a\x01\x00\x01\x00\x80\x00\x00\x00\x00\x00\xff\xff\xff!\xf9\x04\x01\x00\x00\x00\x00,\x00\x00\x00\x00\x01\x00\x01\x00\x00\x02\x02D\x01\x00;"


def _msg(
    html: str = "<html><body><p>Hello</p></body></html>",
    subject: str = "Newsletter de décembre",
    text: str | None = None,
    unsubscribe: str | None = "<mailto:news@example.org?subject=unsubscribe>",
) -> MIMEMultipart:
    msg = MIMEMultipart("mixed")
    msg["Subject"] = subject
    msg["From"] = "Club <news@example.org>"
    msg["Message-ID"] = "<1@example.org>"
    msg["List-Id"] = "<club.example.org>"
    if unsubscribe:
        msg["List-Unsubscribe"] = unsubscribe
    if text is not None:
        msg.attach(MIMEText(text, "plain"))
    msg.attach(MIMEText(html, "html"))
    return msg


def _txt(mapping: dict[str, list[str]]) -> Any:
    return lambda name: mapping.get(name, [])


def _by_name(results: list[sc.CheckResult], name: str) -> list[sc.CheckResult]:
    return [r for r in results if r.name == name]


class TestDnsChecks:
    def test_spf_pass(self) -> None:
        with patch.object(sc, "_txt_records", _txt({"example.org": ["v=spf1 include:mx.ovh.com -all"]})):
            assert sc.check_spf("example.org").status is sc.Status.PASS

    def test_spf_missing_fails(self) -> None:
        with patch.object(sc, "_txt_records", _txt({})):
            assert sc.check_spf("example.org").status is sc.Status.FAIL

    def test_spf_plus_all_fails(self) -> None:
        with patch.object(sc, "_txt_records", _txt({"example.org": ["v=spf1 +all"]})):
            assert sc.check_spf("example.org").status is sc.Status.FAIL

    def test_spf_two_records_fail(self) -> None:
        with patch.object(sc, "_txt_records", _txt({"example.org": ["v=spf1 -all", "v=spf1 ~all"]})):
            assert sc.check_spf("example.org").status is sc.Status.FAIL

    def test_spf_neutral_all_warns(self) -> None:
        with patch.object(sc, "_txt_records", _txt({"example.org": ["v=spf1 mx ?all"]})):
            assert sc.check_spf("example.org").status is sc.Status.WARN

    def test_spf_redirect_passes(self) -> None:
        with patch.object(sc, "_txt_records", _txt({"example.org": ["v=spf1 redirect=_spf.google.com"]})):
            assert sc.check_spf("example.org").status is sc.Status.PASS

    def test_dmarc(self) -> None:
        with patch.object(
            sc, "_txt_records", _txt({"_dmarc.example.org": ["v=DMARC1; p=none; rua=mailto:d@example.org"]})
        ):
            assert sc.check_dmarc("example.org").status is sc.Status.PASS
        with patch.object(sc, "_txt_records", _txt({})):
            assert sc.check_dmarc("example.org").status is sc.Status.FAIL

    def test_dkim_common_selector_found(self) -> None:
        records = {"selector1._domainkey.example.org": ["v=DKIM1; k=rsa; p=MIIB"]}
        with patch.object(sc, "_txt_records", _txt(records)):
            result = sc.check_dkim("example.org", None)
        assert result.status is sc.Status.PASS
        assert "selector1" in result.detail

    def test_dkim_unknown_selector_warns_configured_fails(self) -> None:
        with patch.object(sc, "_txt_records", _txt({})):
            assert sc.check_dkim("example.org", None).status is sc.Status.WARN
            assert sc.check_dkim("example.org", "mysel").status is sc.Status.FAIL

    def test_free_mail_through_foreign_smtp_fails(self) -> None:
        result = sc.check_free_mail_relay("gmail.com", "ssl0.ovh.net")
        assert result is not None and result.status is sc.Status.FAIL
        ok = sc.check_free_mail_relay("gmail.com", "smtp.gmail.com")
        assert ok is not None and ok.status is sc.Status.PASS
        assert sc.check_free_mail_relay("example.org", "ssl0.ovh.net") is None

    def test_dns_error_is_skipped(self) -> None:
        with patch.object(sc, "_txt_records", side_effect=dns.resolver.LifetimeTimeout()):
            results = sc.run_dns_checks(sc.SpamCheckOptions(sender="news@example.org"))
        assert [r.status for r in results] == [sc.Status.SKIP]

    def test_bad_sender(self) -> None:
        results = sc.run_dns_checks(sc.SpamCheckOptions(sender="not-an-address"))
        assert results[0].status is sc.Status.FAIL


class TestHeaderChecks:
    def test_clean_subject(self) -> None:
        assert sc.check_subject("Newsletter de décembre")[0].status is sc.Status.PASS

    @pytest.mark.parametrize(
        "subject",
        ["GRANDE PROMOTION DE NOEL", "Viens vite!!!", "Offre gratuit pour vous", "x" * 90],
    )
    def test_spammy_subject_warns(self, subject: str) -> None:
        assert sc.check_subject(subject)[0].status is sc.Status.WARN

    def test_empty_subject_fails(self) -> None:
        assert sc.check_subject("  ")[0].status is sc.Status.FAIL

    def test_trigger_word_needs_word_boundary(self) -> None:
        assert sc.check_subject("Freedom concert")[0].status is sc.Status.PASS

    def test_missing_unsubscribe_fails(self) -> None:
        results = sc.check_headers(_msg(unsubscribe=None))
        assert _by_name(results, "List-Unsubscribe")[0].status is sc.Status.FAIL

    def test_one_click_without_https_warns(self) -> None:
        msg = _msg()
        msg["List-Unsubscribe-Post"] = "List-Unsubscribe=One-Click"
        assert _by_name(sc.check_headers(msg), "List-Unsubscribe")[0].status is sc.Status.WARN

    def test_https_unsubscribe_passes(self) -> None:
        msg = _msg(unsubscribe="<https://example.org/u>, <mailto:news@example.org>")
        assert _by_name(sc.check_headers(msg), "List-Unsubscribe")[0].status is sc.Status.PASS


class TestContentChecks:
    def test_html_only_warns(self) -> None:
        assert _by_name(sc.check_content(_msg()), "Plain-text part")[0].status is sc.Status.WARN

    def test_text_alternative_passes(self) -> None:
        assert _by_name(sc.check_content(_msg(text="Hello")), "Plain-text part")[0].status is sc.Status.PASS

    def test_large_html_warns(self) -> None:
        big = "<html><body>" + "<p>texte</p>" * 12000 + "</body></html>"
        assert _by_name(sc.check_content(_msg(html=big)), "HTML size")[0].status is sc.Status.WARN

    def test_image_without_text_fails(self) -> None:
        msg = _msg(html='<html><body><img src="cid:a"></body></html>')
        msg.attach(MIMEImage(_GIF, "gif"))
        assert _by_name(sc.check_content(msg), "Image/text ratio")[0].status is sc.Status.FAIL

    def test_image_with_little_text_warns(self) -> None:
        msg = _msg(html='<html><body><p>Short</p><img src="cid:a"></body></html>')
        assert _by_name(sc.check_content(msg), "Image/text ratio")[0].status is sc.Status.WARN

    def test_style_text_not_counted(self) -> None:
        html = "<html><head><style>" + "p{color:red}" * 100 + '</style></head><body><img src="x"></body></html>'
        assert _by_name(sc.check_content(_msg(html=html)), "Image/text ratio")[0].status is sc.Status.FAIL

    def test_executable_attachment_fails(self) -> None:
        msg = _msg()
        part = MIMEText("x")
        part.add_header("Content-Disposition", "attachment", filename="setup.exe")
        msg.attach(part)
        assert _by_name(sc.check_content(msg), "Attachments")[0].status is sc.Status.FAIL


class TestLinkChecks:
    @pytest.mark.parametrize(
        ("anchor", "href", "status"),
        [
            ("Site", "https://example.org/page", None),
            ("Site", "https://bit.ly/abc", sc.Status.WARN),
            ("Site", "http://example.org", sc.Status.WARN),
            ("Site", "http://192.168.1.10/x", sc.Status.FAIL),
            ("www.mybank.com", "https://evil.example/login", sc.Status.FAIL),
            ("www.example.org", "https://example.org/x", None),
            ("https://example.org/page", "https://example.org/page", None),
        ],
    )
    def test_link(self, anchor: str, href: str, status: sc.Status | None) -> None:
        html = f'<html><body><a href="{href}">{anchor}</a></body></html>'
        result = sc.check_links([html])[0]
        assert result.status is (status or sc.Status.PASS)

    def test_mailto_ignored(self) -> None:
        html = '<a href="mailto:x@example.org">www.other.com</a>'
        assert sc.check_links([html])[0].status is sc.Status.PASS


class TestSpamAssassin:
    SPAMC_OUT = (
        b"3.2/5.0\n\nContent analysis details:\n\n pts rule name              description\n"
        b"---- ---------------------- ----------\n"
        b" 0.0 URIBL_BLOCKED          ADMINISTRATOR NOTICE\n"
        b" 1.1 MIME_HTML_ONLY         BODY: Message only has text/html MIME parts\n"
        b" 2.1 HTML_IMAGE_ONLY_08     BODY: HTML: images with 400-800 bytes of words\n"
    )

    def test_spamc_score_and_rules(self) -> None:
        proc = subprocess.CompletedProcess(args=[], returncode=0, stdout=self.SPAMC_OUT)
        with patch.object(sc.subprocess, "run", return_value=proc):
            result, rules = sc.run_spamc(b"raw", ["/usr/bin/spamc"])
        assert result.status is sc.Status.WARN
        assert "3.2 / 5.0" in result.detail
        assert len(rules) == 2
        assert "MIME_HTML_ONLY" in rules[0]

    def test_spamc_over_threshold_fails(self) -> None:
        proc = subprocess.CompletedProcess(args=[], returncode=1, stdout=b"7.5/5.0\n")
        with patch.object(sc.subprocess, "run", return_value=proc):
            assert sc.run_spamc(b"raw", ["spamc"])[0].status is sc.Status.FAIL

    def test_spamc_no_daemon_skips(self) -> None:
        proc = subprocess.CompletedProcess(args=[], returncode=0, stdout=b"0/0\n")
        with patch.object(sc.subprocess, "run", return_value=proc):
            assert sc.run_spamc(b"raw", ["spamc"])[0].status is sc.Status.SKIP
        proc = subprocess.CompletedProcess(args=[], returncode=0, stdout=b"")
        with patch.object(sc.subprocess, "run", return_value=proc):
            assert sc.run_spamc(b"raw", ["spamc"])[0].status is sc.Status.SKIP

    def test_find_spamc_on_path(self) -> None:
        with patch.object(sc.shutil, "which", side_effect=lambda n: f"/usr/bin/{n}"):
            assert sc.find_spamc_command() == ["/usr/bin/spamc"]

    def test_find_spamc_in_running_container(self) -> None:
        which = {"docker": "/usr/local/bin/docker"}.get
        proc = subprocess.CompletedProcess(args=[], returncode=0, stdout=b"true\n")
        with patch.object(sc.shutil, "which", side_effect=which), patch.object(sc.subprocess, "run", return_value=proc):
            assert sc.find_spamc_command() == ["/usr/local/bin/docker", "exec", "-i", "spamd", "spamc"]

    @pytest.mark.parametrize(
        "proc",
        [
            subprocess.CompletedProcess(args=[], returncode=0, stdout=b"false\n"),
            subprocess.CompletedProcess(args=[], returncode=1, stdout=b""),
        ],
    )
    def test_find_spamc_container_stopped_or_missing(self, proc: Any) -> None:
        which = {"docker": "/usr/local/bin/docker"}.get
        with patch.object(sc.shutil, "which", side_effect=which), patch.object(sc.subprocess, "run", return_value=proc):
            assert sc.find_spamc_command() is None

    def test_find_spamc_without_docker(self) -> None:
        with patch.object(sc.shutil, "which", return_value=None):
            assert sc.find_spamc_command() is None

    def test_find_spamc_docker_hangs(self) -> None:
        which = {"docker": "/usr/local/bin/docker"}.get
        with (
            patch.object(sc.shutil, "which", side_effect=which),
            patch.object(sc.subprocess, "run", side_effect=subprocess.TimeoutExpired("docker", 10)),
        ):
            assert sc.find_spamc_command() is None

    def test_no_spamc_no_remote_skips_without_network(self) -> None:
        with patch.object(sc, "find_spamc_command", return_value=None), patch.object(sc.requests, "post") as post:
            result, _ = sc.run_spamassassin(_msg(), allow_remote=False)
        assert result.status is sc.Status.SKIP
        post.assert_not_called()

    def test_postmark(self) -> None:
        response = MagicMock(status_code=200)
        response.json.return_value = {"success": True, "score": "1.4", "report": " 1.4 MIME_HTML_ONLY  html only"}
        with (
            patch.object(sc, "find_spamc_command", return_value=None),
            patch.object(sc.requests, "post", return_value=response) as post,
        ):
            result, rules = sc.run_spamassassin(_msg(), allow_remote=True)
        assert result.status is sc.Status.PASS
        assert rules == [" +1.4 MIME_HTML_ONLY  html only"]
        assert post.call_args.kwargs["timeout"] == sc.REMOTE_TIMEOUT_SECONDS

    def test_postmark_down_skips(self) -> None:
        with patch.object(sc.requests, "post", side_effect=sc.requests.ConnectionError("down")):
            assert sc.run_postmark(b"raw")[0].status is sc.Status.SKIP


class TestReport:
    def test_format_and_failures(self) -> None:
        report = sc.SpamReport(
            results=[sc.CheckResult("SPF", sc.Status.PASS, "ok"), sc.CheckResult("DMARC", sc.Status.FAIL, "none")],
            spamassassin_rules=["+1.1 MIME_HTML_ONLY  x"],
        )
        text = report.format()
        assert report.has_failures
        assert "[FAIL] DMARC" in text
        assert "MIME_HTML_ONLY" in text
        assert "1 fail, 0 warn, 1 pass, 0 skipped" in text

    def test_run_spam_check_without_dns(self) -> None:
        opts = sc.SpamCheckOptions(sender="news@example.org", check_dns=False)
        with patch.object(sc, "find_spamc_command", return_value=None):
            report = sc.run_spam_check(_msg(), opts)
        names = {r.name for r in report.results}
        assert "SPF" not in names
        assert {"Subject", "List-Unsubscribe", "Links", "SpamAssassin"} <= names


def _param(**extra: Any) -> sm.Dict2Class:
    base = {
        "sender": "news@example.org",
        "sendername": "Club",
        "subject": "Newsletter",
        "message": "<html><body><p>Hello ${PRENOM}</p></body></html>",
        "file": [],
        "max_addr_per_mail": 1,
    }
    return sm.Dict2Class({**base, **extra})


class TestSendMailIntegration:
    def test_message_id_falls_back_to_sender_domain(self) -> None:
        msg, _ = sm.build_email(_param(), subject="s", message="hi", bcc="a@b.c")
        assert str(msg["Message-ID"]).endswith("@example.org>")

    def test_one_click_only_with_https_url(self) -> None:
        msg, _ = sm.build_email(_param(), subject="s", message="hi", bcc="a@b.c")
        assert msg["List-Unsubscribe-Post"] is None
        msg, _ = sm.build_email(_param(unsubscribe_url="https://example.org/u"), subject="s", message="hi", bcc="a@b.c")
        assert msg["List-Unsubscribe-Post"] == "List-Unsubscribe=One-Click"
        assert str(msg["List-Unsubscribe"]).startswith("<https://example.org/u>")

    def test_preview_blanks_merge_fields(self) -> None:
        msg = sm.build_preview_message(_param())
        assert "${PRENOM}" not in msg.as_string()

    def test_gate_blocks_on_failure_unless_forced(self, capsys: pytest.CaptureFixture[str]) -> None:
        failing = sc.SpamReport(results=[sc.CheckResult("DMARC", sc.Status.FAIL, "none")])
        with patch.object(sm, "run_spam_check", return_value=failing):
            assert sm.run_pre_send_spam_check(_param()) is False
            assert sm.run_pre_send_spam_check(_param(force=True)) is True
        assert "[FAIL] DMARC" in capsys.readouterr().out

    def test_gate_passes_options(self) -> None:
        ok = sc.SpamReport(results=[sc.CheckResult("SPF", sc.Status.PASS, "")])
        with patch.object(sm, "run_spam_check", return_value=ok) as run:
            assert sm.run_pre_send_spam_check(_param(smtp_host="ssl0.ovh.net", spam_remote=True, dkim_selector="s"))
        opts = run.call_args.args[1]
        assert (opts.smtp_host, opts.allow_remote, opts.dkim_selector) == ("ssl0.ovh.net", True, "s")

    def test_process_profile_stops_when_check_fails(self) -> None:
        args = MagicMock()
        config = {**vars(_param(spam_check=True)), "test": False}
        with (
            patch.object(sm, "_load_config_with_secrets", return_value=config),
            patch.object(sm, "check_mandatory_param", return_value=True),
            patch.object(sm, "process_attachments", return_value=([], None, [])),
            patch.object(sm, "_prepare_message_body", side_effect=lambda p, _c, _f: p),
            patch.object(sm, "_get_cancel_event", return_value=None),
            patch.object(sm, "run_pre_send_spam_check", return_value=False),
            patch.object(sm, "generate_mailing") as gen,
        ):
            assert sm.process_profile(args) == "Error"
        gen.assert_not_called()


class TestPlainTextAlternative:
    HTML = (
        "<html><head><style>p{color:red}</style></head><body>"
        "<h1>Bonjour</h1><p>Concert <b>samedi</b> à 20h.</p>"
        '<img src="cid:logo@inline.img"><a href="https://example.org/agenda">Agenda</a>'
        "</body></html>"
    )

    def test_html_to_text(self) -> None:
        text = sm.html_to_text(self.HTML)
        assert "Bonjour" in text
        assert "Concert samedi à 20h." in text
        assert "[Agenda](https://example.org/agenda)" in text
        assert "cid:" not in text
        assert "color:red" not in text
        assert "<" not in text

    def test_html_body_is_alternative_with_plain_first(self) -> None:
        msg, _ = sm.build_email(_param(), subject="s", message=self.HTML, bcc="a@b.c")
        alternative = msg.get_payload(0)
        assert alternative.get_content_type() == "multipart/alternative"
        plain, related = alternative.get_payload()
        assert plain.get_content_type() == "text/plain"
        assert plain.get_content_charset() == "utf-8"
        assert "samedi à 20h" in plain.get_payload(decode=True).decode("utf-8")
        assert related.get_content_type() == "multipart/related"
        assert related.get_payload(0).get_content_type() == "text/html"

    def test_plain_text_uses_merged_values(self) -> None:
        html = "<html><body><p>Bonjour ${PRENOM}</p></body></html>"
        msg, _ = sm.build_email(
            _param(), subject="s", message=html, bcc="a@b.c", merge_row=["Alice"], merge_header=["PRENOM"]
        )
        plain = next(p for p in msg.walk() if p.get_content_type() == "text/plain")
        assert "Bonjour Alice" in plain.get_payload(decode=True).decode("utf-8")

    def test_plain_text_message_unchanged(self) -> None:
        msg, _ = sm.build_email(_param(), subject="s", message="Hello", bcc="a@b.c")
        assert [p.get_content_type() for p in msg.walk()] == ["multipart/mixed", "text/plain"]

    def test_spam_check_plain_text_part_passes(self) -> None:
        msg, _ = sm.build_email(_param(), subject="s", message=self.HTML, bcc="a@b.c")
        assert _by_name(sc.check_content(msg), "Plain-text part")[0].status is sc.Status.PASS

    def test_html_to_text_collapses_quill_blank_paragraphs(self) -> None:
        html = "<html><body><h2></h2><p>Un</p><p><br></p><p><br></p><p><br></p><p>Deux</p></body></html>"
        text = sm.html_to_text(html)
        assert text == "Un\n\nDeux\n"


class TestListId:
    def test_generated_from_profile_and_sender_domain(self) -> None:
        msg, _ = sm.build_email(_param(profile="Arts Croisés"), subject="s", message="hi", bcc="a@b.c")
        assert msg["List-Id"] == '"Club" <arts-crois-s.example.org>'

    def test_default_label_without_profile(self) -> None:
        assert sm._list_id(_param()) == '"Club" <newsletter.example.org>'

    def test_profile_override(self) -> None:
        assert sm._list_id(_param(list_id="News <news.example.org>")) == "News <news.example.org>"

    def test_no_sendername(self) -> None:
        assert sm._list_id(_param(sendername="", profile="cambristi")) == "<cambristi.example.org>"

    def test_spam_check_warns_when_missing(self) -> None:
        msg = _msg()
        del msg["List-Id"]
        assert _by_name(sc.check_headers(msg), "List-Id")[0].status is sc.Status.WARN
        assert _by_name(sc.check_headers(_msg()), "List-Id")[0].status is sc.Status.PASS


class TestReportGaps:
    """Checks added after a real 2.9/5 newsletter: 6 MB PDF, short text, no body unsubscribe."""

    def test_dmarc_without_rua_warns(self) -> None:
        with patch.object(sc, "_txt_records", _txt({"_dmarc.example.org": ["v=DMARC1; p=quarantine"]})):
            result = sc.check_dmarc("example.org")
        assert result.status is sc.Status.WARN
        assert "rua=" in result.detail

    def test_bulky_message_warns(self) -> None:
        assert sc._check_message_size(6 * 1024 * 1024).status is sc.Status.WARN
        assert sc._check_message_size(11 * 1024 * 1024).status is sc.Status.FAIL
        assert sc._check_message_size(200 * 1024).status is sc.Status.PASS

    def test_large_pdf_attachment_warns(self) -> None:
        from email.mime.application import MIMEApplication

        msg = _msg()
        part = MIMEApplication(b"%PDF" + b"0" * (700 * 1024), _subtype="pdf")
        part.add_header("Content-Disposition", "attachment", filename="Lettre n°1 d'hiver.pdf")
        msg.attach(part)
        result = _by_name(sc.check_content(msg), "Attachments")[0]
        assert result.status is sc.Status.WARN
        assert "Lettre n°1 d'hiver.pdf (0.7 MB)" in result.detail

    def test_short_text_with_image_warns(self) -> None:
        html = "<html><body><p>" + "Bonjour " * 40 + '</p><img src="cid:a"></body></html>'
        assert _by_name(sc.check_content(_msg(html=html)), "Image/text ratio")[0].status is sc.Status.WARN

    def test_long_text_with_image_passes(self) -> None:
        html = "<html><body><p>" + "Bonjour " * 200 + '</p><img src="cid:a"></body></html>'
        assert _by_name(sc.check_content(_msg(html=html)), "Image/text ratio")[0].status is sc.Status.PASS

    def test_plain_alternative_not_counted_twice(self) -> None:
        words = "Bonjour " * 100  # 800 chars: below the limit once, above it if counted twice
        html = f'<html><body><p>{words}</p><img src="cid:a"></body></html>'
        msg = _msg(html=html, text=words)
        assert _by_name(sc.check_content(msg), "Image/text ratio")[0].status is sc.Status.WARN

    @pytest.mark.parametrize(
        "footer",
        [
            "<p>Pour vous désinscrire, répondez STOP</p>",
            '<p><a href="mailto:x@example.org?subject=unsubscribe">ici</a></p>',
            "<p>Uitschrijven</p>",
            "<p>Se désabonner</p>",
        ],
    )
    def test_visible_unsubscribe_found(self, footer: str) -> None:
        msg = _msg(html=f"<html><body><p>News</p>{footer}</body></html>")
        assert _by_name(sc.check_content(msg), "Unsubscribe in body")[0].status is sc.Status.PASS

    def test_visible_unsubscribe_missing_warns(self) -> None:
        assert _by_name(sc.check_content(_msg()), "Unsubscribe in body")[0].status is sc.Status.WARN

    def test_encoded_headers_are_decoded(self) -> None:
        msg = _msg()
        del msg["Subject"]
        del msg["From"]
        msg["Subject"] = "=?utf-8?q?Newsletter_d=C3=A9cembre_2026?="
        msg["From"] = "=?utf-8?q?Arts_Crois=C3=A9s?= <mailing@example.org>"
        results = sc.check_headers(msg)
        assert _by_name(results, "Subject")[0].detail == "Newsletter décembre 2026"
        assert _by_name(results, "From")[0].detail == "Arts Croisés <mailing@example.org>"


class TestUnsubscribeFooter:
    FOOTER = 'Pour vous désinscrire : <a href="${unsubscribe_url}">cliquez ici</a>'
    HTML = "<html><body><p>Bonjour ${PRENOM}</p></body></html>"

    def test_no_footer_configured_leaves_body_unchanged(self) -> None:
        assert sm.add_unsubscribe_footer(self.HTML, _param()) == self.HTML

    def test_inserted_before_body_end_with_mailto(self) -> None:
        out = sm.add_unsubscribe_footer(self.HTML, _param(unsubscribe_footer=self.FOOTER))
        assert out.index("data-unsubscribe-footer") < out.index("</body>")
        assert 'href="mailto:news@example.org?subject=unsubscribe"' in out

    def test_uses_https_url_when_configured(self) -> None:
        param = _param(unsubscribe_footer=self.FOOTER, unsubscribe_url="https://example.org/u")
        assert 'href="https://example.org/u"' in sm.add_unsubscribe_footer(self.HTML, param)

    def test_mailto_placeholder(self) -> None:
        param = _param(unsubscribe_footer='<a href="${unsubscribe_mailto}">x</a>', unsubscribe_url="https://e.org/u")
        assert 'href="mailto:news@example.org?subject=unsubscribe"' in sm.add_unsubscribe_footer(self.HTML, param)

    def test_not_added_twice(self) -> None:
        param = _param(unsubscribe_footer=self.FOOTER)
        once = sm.add_unsubscribe_footer(self.HTML, param)
        assert sm.add_unsubscribe_footer(once, param) == once

    def test_html_without_body_tag(self) -> None:
        out = sm.add_unsubscribe_footer("<html><p>Hi</p></html>", _param(unsubscribe_footer=self.FOOTER))
        assert out.endswith("</div>")

    def test_plain_text_body(self) -> None:
        out = sm.add_unsubscribe_footer("Bonjour", _param(unsubscribe_footer=self.FOOTER))
        assert out.startswith("Bonjour\n\n-- \n")
        assert "Pour vous désinscrire" in out
        assert "<a" not in out

    def test_built_mail_keeps_footer_placeholders_and_merges_body(self) -> None:
        param = _param(unsubscribe_footer=self.FOOTER)
        msg, _ = sm.build_email(
            param, subject="s", message=self.HTML, bcc="a@b.c", merge_row=["Alice"], merge_header=["PRENOM"]
        )
        html = next(p for p in msg.walk() if p.get_content_type() == "text/html").get_payload(decode=True).decode()
        plain = next(p for p in msg.walk() if p.get_content_type() == "text/plain").get_payload(decode=True).decode()
        assert "Bonjour Alice" in html
        assert "mailto:news@example.org?subject=unsubscribe" in html
        assert "Pour vous désinscrire" in plain
        assert _by_name(sc.check_content(msg), "Unsubscribe in body")[0].status is sc.Status.PASS

    def test_blank_merge_does_not_blank_footer(self) -> None:
        param = _param(unsubscribe_footer=self.FOOTER)
        msg, _ = sm.build_email(param, subject="s", message=self.HTML, bcc="a@b.c,c@d.e", blank_merge=True)
        html = next(p for p in msg.walk() if p.get_content_type() == "text/html").get_payload(decode=True).decode()
        assert "mailto:news@example.org?subject=unsubscribe" in html
