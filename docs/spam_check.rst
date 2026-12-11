Spam Check Module
=================

Overview
--------

The **spam_check** module scores a built mailing for spam risk before it is sent.
``sendMail.py --spam-check`` calls it on the message exactly as it will go out
(merge fields blanked) and stops the run when a check fails, unless ``--force`` is given.

Checks:

* **DNS**: SPF, DKIM (profile ``dkim_selector`` or common selectors), DMARC including ``rua=``;
  a free-mail sender relayed through another provider's SMTP server
* **Headers**: subject wording, From display name, Message-ID, List-Id, List-Unsubscribe
* **Content**: plain-text part, HTML size, message size, large or risky attachments,
  image/text balance, visible unsubscribe line
* **Links**: URL shorteners, plain ``http://``, raw IP addresses, link text showing another site
* **SpamAssassin**: ``spamc`` on the ``PATH``, else a running Docker container named ``spamd``,
  else (with ``allow_remote``) Postmark's hosted SpamAssassin

.. automodule:: spam_check
   :members:
   :undoc-members:
   :show-inheritance:

Usage Example
-------------

Check a message built by sendMail::

    import sendMail as sm
    from spam_check import SpamCheckOptions, run_spam_check

    msg = sm.build_preview_message(param)
    report = run_spam_check(
        msg,
        SpamCheckOptions(sender="news@example.org", smtp_host="ssl0.ovh.net", dkim_selector="selector1"),
    )
    print(report.format())
    if report.has_failures:
        ...
