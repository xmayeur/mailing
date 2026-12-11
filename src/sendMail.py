#!/usr/bin/env python
"""Bulk email campaign management system for organizations.

Provides functionality for sending email campaigns to subscribers via SMTP or Gmail API,
with support for:
- Google Sheets and CSV subscriber databases
- HTML email templates with inline image support
- Rate limiting and batch processing
- Google Drive integration for attachments
- Markdown to HTML conversion
- Flexible filtering based on subscriber attributes
- Email profiles with IMAP/SMTP configuration

Main usage:
    python src/sendMail.py --profile <profile_name> -s "Subject" [files...]

Key classes:
    Dict2Class: Convert dictionaries to objects

Key functions:
    build_email: Build MIME email message
    send_mail: Send email via SMTP
    send_gmail: Send email via Gmail API
    filter: Filter subscriber rows based on criteria
    generate_mailing: Generate and send campaign emails
"""

from __future__ import annotations

import argparse
import base64
import csv
import email.utils
import imaplib
import logging
import os
import re
import shutil
import ssl
import sys
import tempfile
import threading
import urllib.parse
from collections.abc import Callable
from email import encoders as email_encoders
from email.mime.application import MIMEApplication
from email.mime.base import MIMEBase
from email.mime.image import MIMEImage
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import formataddr
from getpass import getpass
from glob import glob
from os import getenv, mkdir
from os.path import exists, join
from pathlib import Path
from smtplib import SMTP, SMTPAuthenticationError, SMTPException
from time import sleep, time
from typing import Any, cast
from uuid import uuid4

import gspread
import html2text
import markdown2 as md
import requests
import yaml
from bs4 import BeautifulSoup
from getSecrets import get_secret
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient import errors
from googleapiclient.discovery import build
from oauth2client.service_account import ServiceAccountCredentials
from PIL import Image

import googleDriveLib as gd  # noqa: N813
from profile_manager import Profile, ProfileLoadError
from spam_check import SpamCheckOptions, Status, run_spam_check

DEFAULT_LOG_FORMAT = "%(asctime)s | %(levelname)s | %(message)s"
NETWORK_TIMEOUT_SECONDS = 30
_CSP_IMG_DOMAIN = "{_CSP_IMG_DOMAIN}"
_HTML_PARSER = "html.parser"
_CID_INLINE_DOMAIN = "inline.img"
_OP_IS_NOT_EMPTY = "is not empty"
_OP_IS_EQUAL_TO = "is equal to"
_OP_IS_NOT_EQUAL_TO = "is not equal to"
_OP_GREATER_THAN = "greater than"
_OP_LESS_THAN = "less than"
_OP_GREATER_THAN_OR_EQUAL = "greater than or equal to"
_OP_LESS_THAN_OR_EQUAL = "less than or equal to"
_OP_ONE_OF = "one of"
_OP_NOT_ONE_OF = "not one of"
_OP_MATCHES = "matches"
_OP_DOES_NOT_MATCH = "does not match"
_OP_CONTAINS = "contains"
_OP_DOES_NOT_CONTAIN = "does not contain"
_OP_STARTS_WITH = "starts with"
_OP_ENDS_WITH = "ends with"
_OP_IS = "is"
_OP_IS_NOT = "is not"


def get_default_config_path() -> str | int:
    """Get default configuration file path based on OS home directory.

    Returns:
        str | int: Path to sendMail.yml in user's .config directory
        or -1 if file was created with defaults
    """
    home = getenv("USERPROFILE") if os.name == "nt" else getenv("HOME")
    home = home or ""
    cfg = join(home, ".config", "sendMail.yml")
    if not exists(cfg):
        config_dir = join(home, ".config")
        if not exists(config_dir):
            mkdir(config_dir)
        default = {
            "default": {
                "username": "jdoe",
                "password": "",
                "sender": "john.doe@example.com",
                "sendername": "John Doe",
                "database": "subscribers.csv",
                "domain": "example.com",
                "smtp_host": "smtp.example.com",
                "smtp_port": 587,
                "imap_host": "imap.example.com",
                "imap_port": 993,
                "sent_folder": "Sent",
                "pause": 1,
                "default_message": "Hello",
                "styles": "./css/styles.css",
                "filter": {
                    "email": _OP_IS_NOT_EMPTY,
                    "bounced": "is not bounced",
                    "cotisation": "greater than 0",
                    "first_name": 'one of "Jean", "Xavier"',
                },
                "filter_test": {"email": "is john.doe@example.com"},
            }
        }
        with open(cfg, "w") as f:
            yaml.dump(default, f)
        log.warning(
            f"Configuration file created at '{cfg}' with default values - Please configure your default parameters"
        )
        return -1
    return cfg


def init_log(log_file: str | None = None) -> logging.Logger:
    """Initialize logging configuration.

    Sets up logging with default format, level, and optional file handler.

    Args:
        log_file: Path to log file. If None, logs to console only (default: None)

    Returns:
        Configured Logger instance
    """
    logger = logging.getLogger()
    logger.setLevel(logging.INFO)

    formatter = logging.Formatter(DEFAULT_LOG_FORMAT)

    if log_file:
        file_handler = logging.FileHandler(log_file)
        file_handler.setLevel(logging.DEBUG)
        file_handler.setFormatter(formatter)
        logger.addHandler(file_handler)

    return logger


# Use absolute path for log file to work in bundled app
_log_path = str(Path.home() / "sendMail.log")
log = init_log(log_file=_log_path)


# for artscroises profile
def open_google_db_members_sheet(sa: str, sheet_id: str) -> Any:
    """Open Google Sheet and return spreadsheet object.

    Args:
        sa: Service account entry name in secret vault
        sheet_id: Google Sheet ID entry name in secret vault

    Returns:
        gspread Spreadsheet object for reading/writing data
    """
    scope = [
        "https://www.googleapis.com/auth/spreadsheets",
        "https://spreadsheets.google.com/feeds",
        "https://www.googleapis.com/auth/drive",
    ]

    creds = ServiceAccountCredentials.from_json_keyfile_dict(get_secret(sa), cast(Any, scope))
    gc = gspread.authorize(creds)  # pyright: ignore

    spreadsheet_id = get_secret(sheet_id)["ID"]
    wb = gc.open_by_key(spreadsheet_id)
    return wb


def read_all_sheet(wb: Any, sheet_name: str = "") -> list[list[Any]]:
    """Read all values from a Google Sheet.

    Args:
        wb: gspread Spreadsheet object
        sheet_name: Sheet name to read. If empty, reads first sheet

    Returns:
        List of lists containing all sheet values (array of arrays)
    """
    ws = wb.sheet1 if not sheet_name else wb.worksheet(sheet_name)
    return list(ws.get_all_values())


def get_google_sheets_schema(sa: str, sheet_id: str) -> list[str]:
    """Extract field names (header row) from Google Sheet for validation.

    Args:
        sa: Service account entry name in secret vault
        sheet_id: Google Sheet ID entry name in secret vault

    Returns:
        List of field names from first row of Google Sheet, or empty list on error
    """
    try:
        wb = open_google_db_members_sheet(sa, sheet_id)
        data = read_all_sheet(wb)
        if data and len(data) > 0:
            # First row contains field names
            headers = [h.strip() for h in data[0] if h.strip()]
            return headers
        return []
    except Exception as e:  # noqa: BLE001
        log.warning("Could not extract Google Sheets schema: %s", e)
        return []


class Dict2Class:
    """Convert dictionary to object with lowercase attribute names.

    Allows dict-like configs to be accessed as objects (obj.key instead of dict['key']).
    All keys are converted to lowercase attribute names.

    Args:
        my_dict: Dictionary to convert to object

    Example:
        config = Dict2Class({'Name': 'John', 'Email': 'j@example.com'})
        config.name  # 'John'
        config.email  # 'j@example.com'
    """

    def __init__(self, my_dict: dict[str, Any]) -> None:
        for key in my_dict:
            object.__setattr__(self, key.lower(), my_dict[key])

    def __getattr__(self, name: str) -> Any:
        raise AttributeError(f"'{type(self).__name__}' object has no attribute '{name}'")

    def __setattr__(self, name: str, value: Any) -> None:
        object.__setattr__(self, name, value)


def guess_type(filepath: str) -> str | None:
    """Detect MIME type of a file by content or extension.

    Tries magic-based detection first (file content), falls back to
    extension-based guessing if magic not available.

    Args:
        filepath: Path to file to identify

    Returns:
        MIME type string (e.g., 'image/png') or None if detection fails
    """
    try:
        import magic  # type: ignore

        result: str | None = magic.from_file(filepath, mime=True)
        return result
    except ImportError:
        import mimetypes

        # Initialize Office file MIME types (not registered on all platforms)
        mimetypes.add_type("application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", ".xlsx")
        mimetypes.add_type(
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            ".docx",
        )
        mimetypes.add_type(
            "application/vnd.openxmlformats-officedocument.presentationml.presentation",
            ".pptx",
        )

        return mimetypes.guess_type(filepath)[0]


def file_to_base64(filepath: str) -> str:
    """Encode file contents as base64 string.

    Handles both local files and HTTP URLs.

    Args:
        filepath: Local file path or HTTP URL

    Returns:
        Base64 encoded file content as string, or empty string on error
    """
    import base64

    encoded_bytes: bytes
    if "http" in filepath:
        img = requests.get(filepath)
        if img.status_code != 200:
            return ""
        encoded_bytes = base64.b64encode(img.content)
    else:
        with open(filepath, "rb") as f:
            encoded_bytes = base64.b64encode(f.read())
    return encoded_bytes.decode("utf-8")


def make_html_images_inline(in_filepath: str, out_filepath: str | None = None) -> str:
    """
    Takes an HTML file and writes a new version with inline Base64 encoded
    images.
    :param in_filepath: Input file path (HTML)
    :type in_filepath: str
    :param out_filepath: Output file path (HTML) - if None, return the data
    :type out_filepath: str
    :returns the html data with inline images
    """
    basepath = os.path.split(in_filepath.rstrip(os.path.sep))[0]
    with open(in_filepath) as file:
        soup = BeautifulSoup(file, _HTML_PARSER)
    for img in soup.find_all("img"):
        src = str(img.attrs.get("src", ""))
        if not src:
            # <img> without src (placeholder/spacer) — nothing to inline
            continue
        if "http" in src:
            img_path = urllib.parse.unquote(src)
        else:
            img_path = urllib.parse.unquote(os.path.join(basepath, src))
        if re.match(r"data:[^;]+;base64,", src):
            # Already an inline base64 data URI — keep as-is
            pass
        else:
            mimetype = guess_type(img_path)
            img.attrs["src"] = f"data:{mimetype};base64,{file_to_base64(img_path)}"

    if out_filepath:
        with open(out_filepath, "w") as of:
            of.write(str(soup))
    return str(soup)


def prepare_html_for_cid(in_filepath: str) -> tuple[str, list[tuple[str, str]]]:
    """Prepare HTML content for embedding inline images as Content-ID (CID) references.

    This function processes an HTML file, reads its content, identifies the <img>
    tags, and replaces their `src` attributes with Content-ID (CID) references,
    allowing the images to be embedded inline in emails. It handles local image
    paths and excludes external or base64-encoded images. A mapping of the local
    image paths and the generated CIDs is returned.

    Args:
        in_filepath: File path to HTML file to process

    Returns:
        Tuple of modified HTML content and list of (path, CID) tuples for embedded images
    """
    basepath = os.path.split(in_filepath.rstrip(os.path.sep))[0]
    with open(in_filepath, encoding="utf-8") as file:
        soup = BeautifulSoup(file, _HTML_PARSER)

    image_paths = []
    for img in soup.find_all("img"):
        src = str(img.attrs.get("src", ""))
        if "http" in src or src.startswith("data:"):
            continue

        # Résoudre le chemin local de l'image
        img_local_path = urllib.parse.unquote(os.path.join(basepath, src))
        if os.path.exists(img_local_path):
            # Créer un CID unique basé sur le nom du fichier ou un UUID
            cid = email.utils.make_msgid(domain=_CID_INLINE_DOMAIN)[1:-1]
            img.attrs["src"] = f"cid:{cid}"
            image_paths.append((img_local_path, cid))

    return str(soup), image_paths


def get_subscriber_reader(param: Any) -> tuple[Any, Any]:
    """
    Returns a reader object and file handle for retrieving subscriber
    data based on the given parameter. The function retrieves the data
    either from a Google Sheets document or a local CSV file, depending
    on the configuration in the parameter. If the database file is not
    found, it logs the error and returns None, None.

    :param param: The configuration object containing details for data
                  retrieval (e.g., Google Sheets credentials or CSV/XLS
                  database path).
    :type param: object
    :return: A tuple consisting of a data reader object (either for
             Google Sheets or CSV) and a file handle. If the database
             is not found, it returns (None, None).
    :rtype: tuple(iterator | None, file | None)
    """
    if param.database is None:
        wb = open_google_db_members_sheet(sa=param.sa, sheet_id=param.sheetid)
        return iter(read_all_sheet(wb)), None

    try:
        if param.database.endswith(".csv"):
            csvfile = open(param.database, newline="", encoding="utf-8-sig")
            return csv.reader(csvfile, delimiter=",", quotechar='"'), csvfile
        else:
            from python_calamine import CalamineWorkbook

            workbook = CalamineWorkbook.from_path(param.database)
            return iter(workbook.get_sheet_by_index(0).to_python()), workbook

    except FileNotFoundError:
        log.critical(f"Fichier introuvable : '{param.database}'")
        return None, None


def get_indices(header: list[Any]) -> dict[str, int]:
    """
    Create a dictionary that maps each header element to its corresponding
    index in the list of headers.

    Args:
        header: List of header values (strings or other types from CSV/sheets).

    Returns:
        Dictionary where keys are string representations of header elements
        and values are their corresponding indices.
    """
    return {str(h): i for i, h in enumerate(header)}


def get_smtp_connection(param: Any) -> SMTP | None:
    """Open SMTP connection with TLS.

    Creates connection to SMTP server, upgrades to TLS, and authenticates
    with provided credentials.

    Args:
        param: Configuration object with smtp_host, smtp_port, username, password

    Returns:
        SMTP connection object, or None if connection failed

    Raises:
        SystemExit: On authentication failure (logs critical error)
    """

    context = ssl.create_default_context(ssl.Purpose.SERVER_AUTH)  # NOSONAR
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.check_hostname = False  # NOSONAR
    context.verify_mode = ssl.CERT_NONE  # NOSONAR

    try:
        conn = SMTP(param.smtp_host, param.smtp_port, timeout=NETWORK_TIMEOUT_SECONDS)
        conn.starttls(context=context)
        conn.ehlo()
        conn.login(param.username, param.password)
        return conn
    except SMTPAuthenticationError:
        log.critical("Invalid SMTP credentials")
        sys.exit(-1)
    except (OSError, SMTPException):
        log.exception("Failed to connect to SMTP")
        return None


def get_gmail_service(param: Any) -> Any:
    """
    Fetches and returns the Gmail service object by authenticating through OAuth2. If valid credentials
    are not found locally, the function retrieves them via authorized secrets or user authentication
    interaction.

    :param param: An object containing the following attributes:
        - token_file: A path to the file holding the user's token information.
        - scopes: A list of OAuth2 scopes required by the Gmail API.
        - token_id: Identifier for fetching the token via secret management.
        - credentials_id: Identifier for fetching OAuth2 client credentials via secret management.
        - SCOPES: A list of OAuth2 scopes required for the authentication process.
    :type param: object
    :return: A Google API client service object for accessing the Gmail API.
    :rtype: googleapiclient.discovery.Resource
    """
    token_file = os.path.expanduser(param.token_file)
    token_dir = os.path.dirname(token_file)
    if token_dir and not os.path.exists(token_dir):
        os.makedirs(token_dir, exist_ok=True)

    if os.path.exists(token_file):
        creds = cast(Credentials, Credentials.from_authorized_user_file(token_file, param.scopes))  # type: ignore[no-untyped-call]
    else:
        creds = None

    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())  # type: ignore[no-untyped-call]
        else:
            credentials = get_secret(param.credentials_id)
            flow = InstalledAppFlow.from_client_config(credentials, param.scopes)
            creds = flow.run_local_server(port=0)
        with open(token_file, "w") as token:
            token.write(creds.to_json())

    return build("gmail", "v1", credentials=creds)


def save_to_sent(param: Any, msg: MIMEMultipart) -> None:
    """Store message in IMAP Sent folder.

    Saves sent email to Sent folder for archival. Retries up to 3 times
    on failure with 10-second delays.

    Args:
        param: Configuration object with imap_host, imap_port, username,
               password, sent_folder, verbose
        msg: Email message (MIMEMultipart) to store
    """
    n = 3
    for attempt in range(n):
        try:
            imap = imaplib.IMAP4_SSL(
                param.imap_host,
                param.imap_port,
                timeout=NETWORK_TIMEOUT_SECONDS,
            )
            imap.login(param.username, param.password)
            imap.append(
                param.sent_folder,
                "\\Seen",
                imaplib.Time2Internaldate(time()),
                msg.as_string().encode("utf8"),
            )
            imap.logout()
            if param.verbose:
                log.info("stored in sent folder")
            return
        except (OSError, imaplib.IMAP4.error) as e:
            if attempt < n - 1:
                log.warning(f"Retrying IMAP storage: {e}")
                sleep(10)
            else:
                log.exception("Error copying to sent folder")  # noqa: BLE001


def _decode_base64_image(src: str, temp_dir: str) -> str | None:
    """Decode a base64-encoded ``data:`` image src and save it to *temp_dir*.

    :return: The path of the saved temp file, or None on error.
    """
    try:
        header, encoded = src.split(",", 1)
        img_data = base64.b64decode(encoded)
        ext = header.split("image/")[1].split(";")[0] if "image/" in header else "png"
        temp_name = email.utils.make_msgid(domain=_CID_INLINE_DOMAIN)[1:-1]
        temp_path = os.path.join(temp_dir, f"embedded_{temp_name}.{ext}")
        with open(temp_path, "wb") as f:
            f.write(img_data)
        return temp_path
    except (ValueError, OSError):
        log.exception("Impossible de traiter l'image en base64")
        return None


def _resize_and_save_image(img_path: str, cid: str, temp_dir: str, max_width: int) -> str | None:
    """Resize *img_path* to *max_width* and save as a JPEG in *temp_dir*.

    :return: Path of the optimised file, or None on error.
    """
    try:
        with Image.open(img_path) as im:
            if im.width > max_width:
                ratio = max_width / float(im.width)
                new_height = int(float(im.height) * float(ratio))
                im = im.resize((max_width, new_height), Image.Resampling.LANCZOS)  # type: ignore[assignment]
            opt_img_path = os.path.join(temp_dir, f"{cid}.jpg")
            im.convert("RGB").save(opt_img_path, "JPEG", quality=75, optimize=True)
        return opt_img_path
    except OSError:
        log.exception(f"Impossible de traiter l'image {img_path}")
        return None


def prepare_html_and_get_images(in_filepath: str, max_width: int = 800) -> tuple[str, list[Any], str]:
    """
    Processes an HTML file to embed inline images and resize them for optimized usage.

    :param in_filepath: The path to the input HTML file.
    :type in_filepath: str
    :param max_width: The maximum allowable width for images. Images wider than this will be resized.
                      Defaults to 800.
    :type max_width: int, optional
    :return: A tuple containing the modified HTML content as a string, a list of inline image metadata
             dictionaries with optimized file paths and their corresponding CID references, and the path
             to the temporary directory used for storing the optimized images.
    :rtype: tuple[str, list[dict[str, str]], str]
    """
    basepath = os.path.split(in_filepath.rstrip(os.path.sep))[0]
    with open(in_filepath, encoding="utf-8") as file:
        soup = BeautifulSoup(file, _HTML_PARSER)

    inline_images = []
    temp_dir = tempfile.mkdtemp()

    for img in soup.find_all("img"):
        src = str(img.attrs.get("src", ""))
        if not src or src.startswith("http"):
            continue

        if src.startswith("data:"):
            img_path = _decode_base64_image(src, temp_dir)
            if img_path is None:
                continue
        else:
            img_path = urllib.parse.unquote(os.path.join(basepath, src))

        if not os.path.exists(img_path):
            continue

        cid = email.utils.make_msgid(domain=_CID_INLINE_DOMAIN)[1:-1]
        opt_img_path = _resize_and_save_image(img_path, cid, temp_dir, max_width)
        if opt_img_path:
            img.attrs["src"] = f"cid:{cid}"
            inline_images.append({"path": opt_img_path, "cid": cid})

    return str(soup), inline_images, temp_dir


def format_message(template: str, row: list[Any], header: list[str]) -> str:
    """Format message by replacing ${field} placeholders with row values.

    Substitutes template placeholders with subscriber data. Placeholders use
    syntax ${column_name} which maps to header column names. Markers are
    resolved independently: a marker for an unknown header or a missing/empty
    value is replaced by an empty string; text that is not a well-formed
    marker is left untouched.

    Args:
        template: Template string with ${field_name} placeholders
        row: List of subscriber values (one per column)
        header: List of column/field names (indices match row)

    Returns:
        Formatted message (a new string; the template is never modified)
    """

    def _replace(m: re.Match[str]) -> str:
        key = m.group(1)
        try:
            value = row[header.index(key)]
        except (ValueError, IndexError):
            return ""
        return "" if value is None else str(value)

    return re.sub(r"\${(.*?)}", _replace, template)


def format_message_blank(template: str) -> str:
    """Replace every well-formed ${field} marker with an empty string.

    Used when one message covers several recipients: no single recipient's
    value may be chosen, so markers blank out instead. Non-marker text is
    left untouched and the template is never modified.

    Args:
        template: Template string possibly containing ${field_name} markers

    Returns:
        New string with all markers replaced by empty strings
    """
    return re.sub(r"\${(.*?)}", "", template)


def _process_file_attachments(args: Any) -> list[str]:
    """Validate and return file attachments from args."""
    files = []
    if args.file:
        for f in args.file:
            if not os.path.isfile(f):
                log.critical(f"File not found: {f}")
                sys.exit(-1)
        files = args.file
    return files


def _process_google_drive_attachments(
    config: dict[str, Any], folder: str = "input"
) -> tuple[list[str], Any, list[Any]]:
    """Download and process attachments from Google Drive."""
    service = None
    google_drive_files: list[Any] = []
    files: list[str] = []

    if "SA" not in config or "mailing_folder" not in config:
        return files, service, google_drive_files

    for f in glob(f"{folder}/*.*"):
        os.remove(f)
    service = gd.connect_google_driver(config["SA"])

    result = gd.get_files(service, folder_id=config["mailing_folder"])
    if result and "files" in result:
        google_drive_files = result["files"]
        gd.download_file(service, google_drive_files, folder)

    files = [f for f in glob(f"{folder}/*.*") if "published" not in f]
    return files, service, google_drive_files


def process_attachments(args: Any, config: dict[str, Any], folder: str = "input") -> tuple[list[str], Any, list[Any]]:
    """
    Processes attachments by either verifying file paths provided in the arguments or downloading files
    from a Google Drive folder and cleaning up the local folder. Returns processed file paths, the Google
    Drive service connection, and metadata about the downloaded files.

    :param args: Command-line arguments containing file paths or other configurations.
    :type args: Namespace
    :param config: Configuration dictionary containing keys like 'SA' for service account and
        'mailing_folder' for desired Google Drive folder ID.
    :type config: dict
    :param folder: Optional path to the local folder used for downloading files. Defaults to "input".
    :type folder: str
    :return: A tuple containing the list of processed file paths, the Google Drive service connection
        object (or None if unused), and metadata about files fetched from Google Drive.
    :rtype: tuple[list[str], Union[Resource, None], list[dict]]
    """
    files = _process_file_attachments(args)
    if files:
        return files, None, []

    files, service, google_drive_files = _process_google_drive_attachments(config, folder)
    return files, service, google_drive_files


def md2html(file_path: str, styles: str | None = None, embed_styles: bool = False) -> str | None:
    """
    Converts a Markdown file to an HTML file with optional styling.

    The function reads a Markdown file, converts its content to an HTML
    document using the `Markdown` library, and writes the resulting HTML
    to a new file. Default and optional CSS styles can be embedded in or
    linked from the resulting HTML document.

    :param file_path: The file path of the Markdown file to be converted.
    :type file_path: str
    :param styles: Optional path to a CSS file for custom styling.
                   Defaults to None.
    :type styles: str, optional
    :param embed_styles: Specifies whether to embed styles directly into
                         the HTML. If True and a valid `styles` path is
                         provided, the CSS content will be embedded as
                         inline styles. Defaults to False.
    :type embed_styles: bool
    :return: The file path of the created HTML file, or None if the process
             fails (e.g., if the Markdown file does not exist).
    :rtype: str or None
    """
    default_styles = """
        body {background-color: PapayaWhip;}
        h1  {color: red; text-align: center}
        h2  {color: darkred; padding-left: 20px;}
        h3, h4, h5  { padding-left: 20px;}
        h6  {color: skyblue;}
        p, b {color: DarkSlateGray;padding-left: 50px;}
        ul  {color: DarkSlateGray;padding-left: 80px;}
        li  {
            color: DarkSlateGray;
            padding-left: 10px;
            }
        img {
            max-width: 1000px;
            height: auto;   display: block;
            margin-left: auto;
            margin-right: auto;
        }
    """

    if not os.path.exists(file_path):
        log.error(f"Le fichier Markdown {file_path} n'existe pas.")
        return None
    else:
        with open(file_path) as f:
            data = f.read()

    converter = md.Markdown(extras=["tables", "header-ids", "cuddled-lists"])
    csp = f"default-src 'self' data:; img-src 'self' {_CSP_IMG_DOMAIN} data:;"

    if styles is None:
        head = f"""
    <!-- Add locale and title header -->
    <head>
        <meta charset="UTF-8">
        <meta http-equiv="Content-Security-Policy" content="{csp}">
        <style>{default_styles}</style>
    </head>

"""
    elif embed_styles and os.path.exists(styles):
        with open(styles) as f:
            default_styles = f.read()
            head = f"""
                <!-- Add locale and title header -->
                <head>
                    <meta charset="UTF-8">
                    <meta http-equiv="Content-Security-Policy"
                          content="{csp}">
                    <style>{default_styles}</style>
                </head>

            """
    else:
        head = f"""
   <!-- Add locale and title header -->
    <head>
        <meta charset="UTF-8">
        <meta http-equiv="Content-Security-Policy" content="{csp}">
        <link rel="stylesheet" href="{styles}">
    </head>
"""

    html = "<html>\n" + head + converter.convert(data) + "\n</html>"
    file_path = file_path.split(".")[0] + ".html"
    with open(file_path, "w") as f:
        f.write(html)
    return file_path


def _unsubscribe_links(param: Any) -> tuple[str | None, str]:
    """Return (https unsubscribe URL or None, mailto unsubscribe link) for the profile."""
    mailto = f"mailto:{param.sender}?subject=unsubscribe"
    url = str(getattr(param, "unsubscribe_url", "") or "")
    return (url if url.startswith("https://") else None), mailto


_FOOTER_MARKER = "data-unsubscribe-footer"


def add_unsubscribe_footer(message: str, param: Any) -> str:
    """Append the profile's ``unsubscribe_footer`` to the body; return *message* unchanged without one.

    The footer is HTML written in the profile. ``${unsubscribe_url}`` becomes the
    profile's https ``unsubscribe_url`` (or the mailto link when there is none) and
    ``${unsubscribe_mailto}`` the mailto link. In an HTML body it goes just before
    ``</body>``, inside a marked ``<div>`` so a body that already holds it (an HTML
    file saved from an earlier send) does not get it twice. A plain-text body gets
    the footer converted to text.
    """
    footer = str(getattr(param, "unsubscribe_footer", "") or "").strip()
    if not footer or not message or _FOOTER_MARKER in message:
        return message
    url, mailto = _unsubscribe_links(param)
    footer = footer.replace("${unsubscribe_url}", url or mailto).replace("${unsubscribe_mailto}", mailto)
    if "<html" not in message:
        return f"{message.rstrip()}\n\n-- \n{html_to_text(footer)}"
    block = (
        f'<div {_FOOTER_MARKER}="1" style="margin-top:2em;padding-top:1em;border-top:1px solid #ccc;'
        f'font-size:smaller;color:#666">{footer}</div>'
    )
    idx = message.lower().rfind("</body>")
    return f"{message[:idx]}{block}\n{message[idx:]}" if idx >= 0 else message + block


def _list_id(param: Any) -> str:
    """Return the RFC 2919 List-Id: ``Sender name <profile.sender-domain>``.

    A profile may set ``list_id`` to override the generated value. Mailing-list
    headers tell receivers the mail is a list, not a one-to-one message.
    """
    custom = getattr(param, "list_id", None)
    if custom:
        return str(custom)
    domain = str(param.sender).rpartition("@")[2].lower() or "localhost"
    label = re.sub(r"[^a-z0-9-]+", "-", str(getattr(param, "profile", None) or "newsletter").lower()).strip("-")
    name = str(getattr(param, "sendername", "") or "").replace('"', "")
    list_label = f"<{label or 'newsletter'}.{domain}>"
    return f'"{name}" {list_label}' if name else list_label


def _set_email_headers(
    msg: MIMEMultipart,
    param: Any,
    subject: str,
    to: str,
    cc: str,
    bcc: str | None,
) -> tuple[str | None, str | None]:
    """Populate standard headers on *msg* and return the (possibly swapped) to/bcc pair."""
    msg["Subject"] = subject
    msg["From"] = formataddr((param.sendername, param.sender))
    msg["List-Id"] = _list_id(param)
    unsubscribe_url, unsubscribe_mail = _unsubscribe_links(param)
    if unsubscribe_url:
        # RFC 8058: one-click unsubscribe is only valid with an https URI.
        msg["List-Unsubscribe"] = f"<{unsubscribe_url}>, <{unsubscribe_mail}>"
        msg["List-Unsubscribe-Post"] = "List-Unsubscribe=One-Click"
    else:
        msg["List-Unsubscribe"] = f"<{unsubscribe_mail}>"
    if param.max_addr_per_mail == 1:
        to = bcc  # type: ignore
        bcc = None
        msg["To"] = to
    else:
        msg["To"] = f"{to},{formataddr((param.sendername, param.sender))}"
    if cc:
        msg["Cc"] = cc
    if bcc:
        msg["Bcc"] = bcc
    msg["Date"] = email.utils.formatdate(localtime=True)
    # A missing Message-ID raises spam scores; fall back to the sender's domain.
    msgid_domain = getattr(param, "domain", None) or str(param.sender).rpartition("@")[2] or None
    msg["Message-ID"] = email.utils.make_msgid(idstring=str(uuid4()), domain=msgid_domain)
    return to, bcc


def _process_html_attachment(att: str, param: Any, all_inline_images: list[Any], temp_dirs: list[str]) -> str:
    """Convert Markdown to HTML if needed, then extract inline images. Returns the HTML body."""
    is_md = att.endswith("md")
    if is_md:
        result = md2html(
            att,
            styles=param.styles if hasattr(param, "styles") else None,
            embed_styles=True,
        )
        if result is None:
            return ""
        att = result
    html_content, found_images, t_dir = prepare_html_and_get_images(att)
    all_inline_images.extend(found_images)
    temp_dirs.append(t_dir)
    if is_md and not hasattr(param, "keep-html"):
        os.remove(att)  # pyright: ignore
    return html_content


def _process_binary_attachment(att: str, msg: MIMEMultipart) -> None:
    """Attach any file to *msg*; uses MIME subtype derived from extension."""
    with open(att, "rb") as f:
        content = f.read()
    if att.endswith("pdf"):
        part: MIMEBase = MIMEApplication(content, _subtype="pdf")
        part.add_header("Content-Disposition", "attachment", filename=os.path.basename(att))
    elif att.endswith("txt"):
        part = MIMEText(content.decode())
        part.add_header("Content-Disposition", "attachment", filename=os.path.basename(att))
    else:
        part = MIMEBase("application", "octet-stream")
        part.set_payload(content)
        email_encoders.encode_base64(part)
        part.add_header("Content-Disposition", "attachment", filename=os.path.basename(att))
    msg.attach(part)


def _attach_body(
    msg: MIMEMultipart,
    msg_related: MIMEMultipart,
    message: str,
    all_inline_images: list[Any],
) -> None:
    """Attach the message body and any inline images to *msg*.

    An HTML body is sent as ``multipart/alternative``: a text/plain version
    first, then the ``multipart/related`` HTML with its inline images. HTML-only
    mail is scored as spam (SpamAssassin MIME_HTML_ONLY) and is unreadable in
    text-only clients.
    """
    if not message:
        return
    if "<html" in message:
        msg_related.attach(MIMEText(message, "html"))
        _attach_inline_images(msg_related, all_inline_images)
        alternative = MIMEMultipart("alternative")
        alternative.attach(MIMEText(html_to_text(message), "plain", "utf-8"))
        alternative.attach(msg_related)
        msg.attach(alternative)
    else:
        msg.attach(MIMEText(message, "plain"))


def _attach_inline_images(msg_related: MIMEMultipart, all_inline_images: list[Any]) -> None:
    """Attach each inline image to *msg_related* under its Content-ID."""
    for img_info in all_inline_images:
        try:
            with open(img_info["path"], "rb") as f:
                img_part = MIMEImage(f.read())
            img_part.add_header("Content-ID", f"<{img_info['cid']}>")
            img_part.add_header(
                "Content-Disposition",
                "inline",
                filename=os.path.basename(img_info["path"]),
            )
            msg_related.attach(img_part)
        except (OSError, TypeError):
            log.exception(f"Error attaching inline image {img_info['path']}")


def html_to_text(html: str) -> str:
    """Convert an HTML mail body to readable plain text for the text/plain part.

    Images are dropped (inline ``cid:`` images mean nothing in plain text),
    links are kept as Markdown ``[text](url)``, and lines are not hard
    wrapped so mail clients can reflow them.
    """
    converter = html2text.HTML2Text()
    converter.body_width = 0
    converter.ignore_images = True
    converter.ignore_emphasis = True
    converter.unicode_snob = True
    text = str(converter.handle(html))
    # Drop Markdown hard-break spaces and the blank runs left by Quill's empty <p><br></p>.
    # Also drop heading markers left alone by empty <h1>-<h6> tags.
    text = "\n".join("" if re.fullmatch(r"#+", line.strip()) else line.rstrip() for line in text.splitlines())
    return re.sub(r"\n{3,}", "\n\n", text).strip() + "\n"


def build_email(
    param: Any,
    subject: str = "",
    to: str = "",
    cc: str = "",
    bcc: str | None = None,
    message: str = "",
    images: str | list[str] | None = None,
    attachments: list[str] | str | None = None,
    merge_row: list[Any] | None = None,
    merge_header: list[str] | None = None,
    blank_merge: bool = False,
) -> tuple[MIMEMultipart, list[str]]:
    """Build MIME email message with attachments and inline images.

    Constructs multipart email with headers, body, inline images, and
    attachments. Supports HTML/text bodies, inline CID images, and file
    attachments.

    Args:
        param: Configuration object with sender details
        subject: Email subject line
        to: Comma-separated To addresses
        cc: Comma-separated CC addresses
        bcc: Comma-separated BCC addresses
        message: HTML or text email body
        images: File path(s) of inline images (str or list)
        attachments: File path(s) of attachments (str or list)
        merge_row: Subscriber row for merge-field substitution (single-recipient
            batches); None to skip substitution
        merge_header: Header names matching merge_row (same order)
        blank_merge: Replace all merge-field markers with empty strings
            (multi-recipient batches) instead of using merge_row/merge_header

    Returns:
        Tuple of (MIME message object, list of recipient addresses)
    """
    # Merge-field substitution on the subject (011-database-merge-fields):
    # per-recipient values for single-recipient batches, blank otherwise.
    if blank_merge:
        subject = format_message_blank(subject)
    elif merge_row is not None and merge_header is not None:
        subject = format_message(subject, merge_row, merge_header)

    msg = MIMEMultipart("mixed")
    to, bcc = _set_email_headers(msg, param, subject, to, cc, bcc)  # type: ignore

    msg_related = MIMEMultipart("related")
    all_inline_images: list[dict[str, str]] = []
    temp_dirs: list[str] = []

    for img_path in [images] if isinstance(images, str) else (images or []):
        if os.path.exists(img_path):
            cid = email.utils.make_msgid(domain=_CID_INLINE_DOMAIN)[1:-1]
            all_inline_images.append({"path": img_path, "cid": cid})

    for att in [attachments] if isinstance(attachments, str) else (attachments or []):
        if att.endswith(("htm", "html", "md")):
            message = _process_html_attachment(att, param, all_inline_images, temp_dirs)
        else:
            _process_binary_attachment(att, msg)

    # Merge-field substitution on the final body content (011): must run here,
    # after an HTML/Markdown attachment has supplied the actual body, otherwise
    # markers composed in the editor (sent as an HTML file) are never replaced.
    if blank_merge:
        message = format_message_blank(message)
    elif merge_row is not None and merge_header is not None:
        message = format_message(message, merge_row, merge_header)

    # After merge substitution, so the footer's own ${...} placeholders are not blanked.
    message = add_unsubscribe_footer(message, param)
    _attach_body(msg, msg_related, message, all_inline_images)

    # None → "" so the header swap (_set_email_headers may set bcc=None)
    # never leaks a literal "None" entry into the recipient list.
    recipients = [r.strip() for r in f"{to or ''},{cc or ''},{bcc or ''}".split(",") if r.strip()]
    msg._temp_dirs = temp_dirs  # type: ignore

    return msg, recipients


def _collect_attachments(param: Any) -> list[str]:
    """Combine the HTML/Markdown file(s) and user-selected attachments (T016).

    ``param.file`` is already a list (from the CLI or editor.py).
    """
    all_attachments: list[str] = list(param.file) if param.file else []
    if hasattr(param, "attachment") and param.attachment:
        if isinstance(param.attachment, list):
            all_attachments.extend(param.attachment)
        else:
            all_attachments.append(param.attachment)
    return all_attachments


def _cleanup_temp_dirs(msg: MIMEMultipart, verbose: bool = False) -> None:
    """Remove the temporary image folders that build_email recorded on *msg*."""
    for d in getattr(msg, "_temp_dirs", []):
        try:
            shutil.rmtree(d)
            if verbose:
                log.info(f"Dossier temporaire supprimé : {d}")
        except OSError:
            log.exception(f"Erreur lors du nettoyage de {d}")


def build_preview_message(param: Any) -> MIMEMultipart:
    """Build the mailing exactly as sent, with merge fields blanked and no subscriber data.

    The caller must pass the result to :func:`_cleanup_temp_dirs` when done.
    """
    attachments = _collect_attachments(param)
    msg, _recipients = build_email(
        param=param,
        subject=str(param.subject or ""),
        message=param.message or "",
        bcc=str(param.sender),
        attachments=attachments if attachments else None,
        blank_merge=True,
    )
    return msg


def run_pre_send_spam_check(param: Any) -> bool:
    """Print the spam-check report; return False when sending should stop.

    Sending stops when a check fails, unless ``--force`` was given.
    """
    msg = build_preview_message(param)
    try:
        report = run_spam_check(
            msg,
            SpamCheckOptions(
                sender=str(param.sender),
                smtp_host=getattr(param, "smtp_host", None),
                dkim_selector=getattr(param, "dkim_selector", None),
                allow_remote=bool(getattr(param, "spam_remote", False)),
            ),
        )
    finally:
        _cleanup_temp_dirs(msg)
    print(report.format())  # noqa: T201 — user-facing CLI report; the logger has no console handler
    log.info(f"Spam check: {report.count(Status.FAIL)} fail, {report.count(Status.WARN)} warn")
    if report.has_failures and not getattr(param, "force", False):
        log.error("Spam check failed: mailing not sent (use --force to send anyway)")
        print("Mailing not sent: fix the FAIL lines above, or add --force to send anyway.")  # noqa: T201
        return False
    return True


def _build_and_send(param: Any, addressees: list[Any], row: list[Any], header: list[str]) -> bool:
    """Build one email batch and dispatch it via SMTP or Gmail, then clean up temp dirs.

    Merge-field substitution happens inside :func:`build_email` (on the final
    body and subject): with a single addressee, ``${FIELD}`` markers are
    replaced by the recipient's values; with several addressees sharing one
    message, markers are blanked so no subscriber's data reaches the other
    recipients.

    :return: True if the message was sent, False if sending was skipped or failed.
    :rtype: bool
    """
    if param.donotsend:
        log.info("do not sent activated")
        return False
    blank_merge = len(addressees) > 1
    all_attachments = _collect_attachments(param)
    msg, recipients = build_email(
        param=param,
        subject=str(param.subject or ""),
        message=param.message or "",
        bcc=",".join(addressees),
        attachments=all_attachments if all_attachments else None,
        merge_row=None if blank_merge else row,
        merge_header=None if blank_merge else header,
        blank_merge=blank_merge,
    )
    try:
        if hasattr(param, "smtp_host"):
            result = send_mail(param=param, message=msg, recipients=recipients)
            return bool(result)
        else:
            return send_gmail(get_gmail_service(param), message=msg) is not None
    finally:
        _cleanup_temp_dirs(msg, bool(param.verbose))


def _skip_to_index(reader: Any, from_index: int) -> int:
    """Advance *reader* past records before *from_index* and return the updated row index."""
    log.debug(f"Reprise à l'index {from_index}")
    idx = 1
    for _ in range(2, from_index):
        next(reader, None)
        idx += 1
    return idx


def _get_cancel_event(param: Any) -> threading.Event | None:
    """Return param.cancel_event if it is a real threading.Event, else None."""
    cancel_event = getattr(param, "cancel_event", None)
    return cancel_event if isinstance(cancel_event, threading.Event) else None


def _flush_batch(
    param: Any,
    addressees: list[Any],
    row: list[Any],
    header: list[str],
    pause: int,
    recipient_count: int,
    max_mail_per_hour: int,
) -> None:
    """Dispatch the current addressee batch and enforce rate limiting."""
    _build_and_send(param, addressees, row, header)
    cancel_event = _get_cancel_event(param)
    if cancel_event is not None:
        cancel_event.wait(pause)
        if recipient_count % max_mail_per_hour == 0 and not cancel_event.is_set():
            log.info("Hourly mail limit reached; pausing for up to one hour.")
            cancel_event.wait(3600)
    else:
        sleep(pause)
        if recipient_count % max_mail_per_hour == 0:
            log.info("Hourly mail limit reached; pausing for one hour.")
            sleep(3600)


def _contains_merge_marker(text: str | None) -> bool:
    """True if *text* contains at least one well-formed ${FIELD} marker."""
    if not text:
        return False
    return re.search(r"\${(.*?)}", text) is not None


def _message_has_merge_fields(param: Any) -> bool:
    """True if any merge-field marker appears in the outgoing message content.

    Scans the message body, the subject, and any HTML/Markdown attachment file
    (the editor sends its composed page as an attachment with an empty
    message). Malformed constructs are not markers and do not count.
    """
    candidates: list[str] = []
    for attr in ("message", "subject"):
        value = getattr(param, attr, None)
        if isinstance(value, str):
            candidates.append(value)
    files = getattr(param, "file", None)
    paths = files if isinstance(files, list) else ([files] if files else [])
    for path in paths:
        if isinstance(path, str) and path.endswith(("htm", "html", "md")) and os.path.exists(path):
            try:
                with open(path, encoding="utf-8", errors="replace") as f:
                    candidates.append(f.read())
            except OSError:
                log.debug("Could not read attachment for merge-field scan: %s", path)
    return any(_contains_merge_marker(text) for text in candidates)


def generate_mailing(param: Any) -> str:
    """
    Generates and sends emails to a list of subscribers based on provided parameters and subscriber information.

    This function reads a list of recipients from a CSV file and sends them emails in batched groups. The
    function supports various profiles for filtering recipients, skipping initial records, and processing
    up to a certain index. It respects constraints like maximum recipients per email, maximum emails
    sent per hour, and pauses between batches. The email messages can include custom formatting, attachments,
    and can be sent using different email delivery methods based on the profile.

    If an error occurs during execution, the function logs the error and attempts to finish gracefully.

    :param param: An object containing configuration attributes required to generate, filter, and send emails.
                  The attributes include limits, filters, email parameters, and operational flags.
    :type param: Any
    :return: A string "OK" if email generation and sending complete successfully, or "Error" if an error occurs.
    :rtype: str
    """
    try:
        max_add = param.max_addr_per_mail
        pause = param.pause
        max_mail_per_hour = param.max_mails_per_hour
    except AttributeError as e:
        log.critical(f"Clé de configuration manquante : {e}")
        return "Config Key Error"

    # Safety (011): markers require per-recipient substitution; a shared
    # message would blank them (or, historically, leak another row's values).
    if max_add > 1 and _message_has_merge_fields(param):
        log.info("Merge fields detected in message; forcing max_addr_per_mail=1 " "(per-recipient substitution)")
        max_add = 1

    reader, file_object = get_subscriber_reader(param)
    if not reader:
        return "Reader Error"

    try:
        header = next(reader, None)
        if not header:
            return "Header Error"
        indices = get_indices(header)

        current_row_idx = 1
        if param.from_index:
            current_row_idx = _skip_to_index(reader, int(param.from_index))

        addressees, batch_rows, recipient_count, mail_batch_count = [], [], 0, 0
        start_time = time()
        row = None
        cancel_event = _get_cancel_event(param)
        cancelled = False

        for row in reader:
            if cancel_event is not None and cancel_event.is_set():
                cancelled = True
                break
            current_row_idx += 1
            if param.to_index and current_row_idx > int(param.to_index):
                break
            if filter(param.filter, row, indices):
                continue

            addressees.append(row[indices["email"]])
            batch_rows.append(row)
            recipient_count += 1
            if len(addressees) >= max_add:
                log.info(f"Envoi à {len(addressees)} destinataires (Index: {current_row_idx})")
                _flush_batch(
                    param,
                    addressees,
                    batch_rows[-1],
                    header,
                    pause,
                    recipient_count,
                    max_mail_per_hour,
                )
                addressees, batch_rows, mail_batch_count = [], [], mail_batch_count + 1
                if cancel_event is not None and cancel_event.is_set():
                    cancelled = True
                    break

        if cancelled:
            log.warning(
                f"Envoi annulé par l'utilisateur. {recipient_count} adresses traitées en {mail_batch_count} envois."
            )
            return "CANCELLED"

        if addressees:
            log.info(f"Envoi final à {len(addressees)} destinataires.")
            # 011 fix: use the last batched recipient's row — `row` here is the
            # last row READ, which may have been filtered out entirely.
            _build_and_send(param, addressees, batch_rows[-1], header)
            mail_batch_count += 1

        log.info(
            f"Terminé. {recipient_count} adresses traitées en {mail_batch_count} envois ({int(time() - start_time)}s)"
        )
        return "OK"
    finally:
        if file_object:
            file_object.close()


_FILTER_OPS = [
    # Longer operators first to avoid substring matches
    _OP_DOES_NOT_CONTAIN,
    _OP_DOES_NOT_MATCH,
    "does not",
    _OP_IS_NOT_EMPTY,
    _OP_IS_NOT_EQUAL_TO,
    _OP_IS_NOT,
    _OP_GREATER_THAN_OR_EQUAL,
    _OP_LESS_THAN_OR_EQUAL,
    _OP_IS_EQUAL_TO,
    _OP_GREATER_THAN,
    _OP_LESS_THAN,
    "is empty",
    _OP_CONTAINS,
    _OP_STARTS_WITH,
    _OP_ENDS_WITH,
    _OP_MATCHES,
    _OP_ONE_OF,
    _OP_NOT_ONE_OF,
    "not in",
    _OP_IS,
    "in",
    "gt",
    "lt",
    "ge",
    "le",
    "eq",
    "ne",
]


def _parse_filter_expr(v: str, _k: str) -> tuple[str, Any]:
    """Parse operator and test value from a filter expression string.

    Raises ValueError when the operator is unrecognised.
    """
    if not v or not isinstance(v, str):
        raise ValueError("Filter value is empty or invalid")

    op = _FILTER_OPS[[v.find(x + " ") for x in _FILTER_OPS].index(0)]

    test_value: Any = v.split(op)[1].strip()
    if "not " in test_value:
        op += " not"
        test_value = test_value.split("not")[1].strip()
    if "empty" in test_value:
        op += " empty"
        test_value = None
    elif test_value and "," in test_value:
        test_value = test_value.replace(" ", "").split(",")
    return op, test_value


def _eval_numeric(fv: float, tv_raw: Any, op: str, _k: str) -> bool:
    """Evaluate a numeric comparison between *fv* and *tv_raw* using *op*."""
    try:
        tv = float(tv_raw)
    except (ValueError, TypeError):
        return False

    operators: dict[str, Any] = {
        "ge": lambda a, b: a >= b,
        "greater or equal to": lambda a, b: a >= b,
        _OP_GREATER_THAN_OR_EQUAL: lambda a, b: a >= b,
        "gt": lambda a, b: a > b,
        "greater than": lambda a, b: a > b,
        _OP_GREATER_THAN: lambda a, b: a > b,
        "le": lambda a, b: a <= b,
        "less or equal to": lambda a, b: a <= b,
        _OP_LESS_THAN_OR_EQUAL: lambda a, b: a <= b,
        "lt": lambda a, b: a < b,
        "less than": lambda a, b: a < b,
        _OP_LESS_THAN: lambda a, b: a < b,
        "eq": lambda a, b: a == b,
        _OP_IS_EQUAL_TO: lambda a, b: a == b,
        "ne": lambda a, b: a != b,
        _OP_IS_NOT_EQUAL_TO: lambda a, b: a != b,
    }
    result: bool = operators.get(op, lambda a, b: True)(fv, tv)  # noqa: ARG005
    return result


def _eval_regex(test_value: Any, field_value: str, negate: bool = False) -> bool:
    """Evaluate regex match. Returns False on error, respecting negate flag."""
    if not test_value:
        return True if negate else False
    try:
        match = bool(re.search(test_value, field_value))
        return (not match) if negate else match
    except re.error:
        return True if negate else False


def _eval_string(field_value: str, test_value: Any, op: str) -> bool:
    """Evaluate a string/membership comparison."""
    return _do_string_eval(field_value, test_value, op)


def _do_string_eval(field_value: str, test_value: Any, op: str) -> bool:
    """Helper to evaluate string operations."""
    handlers: dict[tuple[str, ...], Callable[[], bool]] = {
        ("in", "one of", _OP_ONE_OF): lambda: field_value in test_value,
        ("not in", "none of", _OP_NOT_ONE_OF): lambda: field_value not in test_value,
        ("is", _OP_IS_EQUAL_TO, _OP_IS): lambda: field_value == test_value,
        ("is not", _OP_IS_NOT_EQUAL_TO, _OP_IS_NOT): lambda: field_value != test_value,
        (_OP_IS_NOT_EMPTY,): lambda: field_value != "" and field_value is not None,
        ("is empty",): lambda: field_value == "" or field_value is None,
        ("contains", _OP_CONTAINS): lambda: (bool(test_value in field_value) if test_value else False),
        ("does not contain", _OP_DOES_NOT_CONTAIN): lambda: (
            bool(test_value not in field_value) if test_value else True
        ),
        ("starts with", _OP_STARTS_WITH): lambda: (bool(field_value.startswith(test_value)) if test_value else False),
        ("ends with", _OP_ENDS_WITH): lambda: (bool(field_value.endswith(test_value)) if test_value else False),
        ("matches", _OP_MATCHES): lambda: _eval_regex(test_value, field_value, negate=False),
        ("does not match", _OP_DOES_NOT_MATCH): lambda: _eval_regex(test_value, field_value, negate=True),
    }

    for ops, handler in handlers.items():
        if op in ops:
            return handler()
    return True


_NUMERIC_STRIP = str.maketrans("", "", "$€£¥₹₩₽¢₪₫฿₴₦ \xa0 \t")

# Magnitude-only operators: if field is not numeric, exclude the row (no string fallback)
_MAGNITUDE_OPS = frozenset(
    [
        "gt",
        "greater than",
        _OP_GREATER_THAN,
        "lt",
        "less than",
        _OP_LESS_THAN,
        "ge",
        "greater or equal to",
        _OP_GREATER_THAN_OR_EQUAL,
        "le",
        "less or equal to",
        _OP_LESS_THAN_OR_EQUAL,
    ]
)

# Equality operators: try numeric first, fall back to string when field is not numeric
_EQUALITY_OPS = frozenset(["eq", "ne", _OP_IS_EQUAL_TO, _OP_IS_NOT_EQUAL_TO])

# All operators that should use numeric path when field parses as number
_NUMERIC_OPS = _MAGNITUDE_OPS | _EQUALITY_OPS

# Operators that test presence -- always string, never numeric
_PRESENCE_OPS = frozenset(["is empty", _OP_IS_NOT_EMPTY])


def _parse_numeric(s: str) -> float:
    """Parse numeric value, stripping currency symbols and normalising separators.

    Handles European (1.500,00) and American (1,500.00) thousands separators
    by detecting which separator comes last (= decimal separator).
    """
    cleaned = s.translate(_NUMERIC_STRIP)
    if cleaned.startswith("(") and cleaned.endswith(")"):
        cleaned = "-" + cleaned[1:-1]
    has_dot = "." in cleaned
    has_comma = "," in cleaned
    if has_dot and has_comma:
        if cleaned.rindex(",") > cleaned.rindex("."):
            cleaned = cleaned.replace(".", "").replace(",", ".")
        else:
            cleaned = cleaned.replace(",", "")
    elif has_comma:
        cleaned = cleaned.replace(",", ".")
    return float(cleaned)


def _evaluate_condition(field_value: str, op: str, test_value: Any, _k: str) -> bool:
    """Return True when *field_value* satisfies *op* against *test_value*."""
    if op in _PRESENCE_OPS:
        return _eval_string(field_value, test_value, op)
    try:
        fv = _parse_numeric(str(field_value))
        if op in _NUMERIC_OPS:
            return _eval_numeric(fv, test_value, op, _k)
        return _eval_string(field_value, test_value, op)
    except (ValueError, AttributeError):
        if op in _MAGNITUDE_OPS:
            # Non-parseable field cannot satisfy magnitude comparison
            return False
        return _eval_string(field_value, test_value, op)


def filter(filter: dict[str, str], row: list[Any], indices: dict[str, int]) -> bool:  # noqa: A001, A002
    """Filter row: return True if should be EXCLUDED, False if INCLUDED.

    Applies filter conditions to subscriber row. All filter conditions must
    match for row to be included (AND logic).

    Supported operations: is, is not, gt, lt, ge, le, in, not in,
    is empty, is not empty, contains, does not contain, starts with, ends with,
    matches, does not match, and their aliases (e.g., "greater than", "one of").

    Args:
        filter: Dict of {field_name: "operator value"} (e.g., {"status": "is active"})
        row: List of subscriber field values
        indices: Dict mapping field names to column indices

    Returns:
        True if row should be filtered OUT (excluded), False if INCLUDED
    """
    if not filter:
        return False

    result = True
    for k, v in filter.items():
        field_value = row[indices[k]] if k in indices and indices[k] < len(row) else None
        if field_value is None:
            return True
        try:
            op, test_value = _parse_filter_expr(v, k)
        except ValueError:
            return True
        res = _evaluate_condition(field_value, op, test_value, k)
        if not res:
            return True
        result = result and res

    return not result


def send_gmail(service: Any, message: Any = None) -> Any:
    """
    Sends an email message using the Gmail API.

    This function encodes the message in Base64 and uses the provided Gmail service
    to send the email. It handles errors and logs any failures.

    :param service: An authorized Gmail API service instance.
    :type service: googleapiclient.discovery.Resource
    :param message: The email message as a MIME object.
    :type message: MIMEMultipart or MIMEText
    :return: The sent message resource if successful, None otherwise.
    :rtype: dict or None
    """
    encoded_message = base64.urlsafe_b64encode(message.as_bytes()).decode()

    body = {"raw": encoded_message}
    try:
        return service.users().messages().send(userId="me", body=body).execute()
    except errors.HttpError:
        log.exception(f"Error sending message to {message['To']}")
        return None


def _attempt_smtp_send(param: Any, message: Any, recipients: Any, attempt: int) -> bool:
    """Single SMTP send attempt; returns True on success."""
    conn = get_smtp_connection(param)
    if not conn:
        return False
    try:
        conn.sendmail(message["From"], recipients, message.as_string())  # pyright: ignore
        conn.quit()
        if param.verbose:  # pyright: ignore
            log.info("sent")
        return True
    except (OSError, SMTPException):
        log.exception(f"SMTP error on attempt {attempt + 1}")
        if attempt == 0:
            sleep(10)
        return False


def send_mail(param: Any = None, message: Any = None, recipients: Any = None) -> bool:
    """
    Send an email message to specified recipients using SMTP.

    This function attempts to send an email message to the specified list of
    recipients using an SMTP connection. It retries sending the email up to two
    times in case of a failure. Logging and other functionalities depend on the
    settings provided in the `param` object. The email is saved to the sent records
    if it is successfully sent.

    Args:
        param: Configuration object that determines the behavior of the email-sending process
        message: The email message to be sent with "From" field populated
        recipients: List of recipient email addresses

    Returns:
        Boolean indicating whether the email was successfully sent
    """
    if param.verbose:  # pyright: ignore
        log.info(f"Sending email to {recipients}")
    success = False
    for attempt in range(2):
        if _attempt_smtp_send(param, message, recipients, attempt):
            success = True
            break
    if success and message:
        save_to_sent(param, message)
    return success


def get_newsletter_name(files: list[str], args: Any) -> Any:
    """
    Parses given files and updates newsletter-related attributes in the provided arguments.

    The function analyses filenames and their extensions to infer newsletter-related details such as
    subject, newsletter name, and message body. It modifies the attributes of the provided `args`
    object accordingly.

    :param files: List of file paths to analyze
    :type files: list[str]
    :param args: Arguments object that holds properties like `subject`, `newsletter_name`, and `message`
    :type args: Any
    :return: Updated arguments object with inferred newsletter details
    :rtype: Any
    """
    # Analyse des fichiers pour le sujet et le corps
    for f in files:
        basename = os.path.basename(f)
        ext = basename.split(".")[-1].lower()
        name_part = basename.split(".")[0]

        if ext in ["pdf", "html", "md"]:
            if not args.subject:
                args.subject = name_part
            if "letter" in name_part.lower() or "lettre" in name_part.lower():
                args.newsletter_name = basename
            if ext == "html":
                args.message = "html"
        elif "body.txt" in basename:
            body_txt = open(f, encoding="utf-8").read()
            args.message = body_txt
            files.remove(f)
    return args


def _load_config_with_secrets(args: Any) -> dict[str, Any]:
    """Merge the profile config with any vault secrets and CLI overrides."""
    config = args.conf[args.profile]

    # Try Profile class for vault_key, fall back to legacy MAILCONFIG
    try:
        vault_key = config.get("vault_key") or config.get("MAILCONFIG") or config.get("mailconfig")
        if vault_key:
            profile = Profile(args.profile, config)
            secret = profile.load_smtp_from_vault()
        else:
            # No vault key configured, use legacy behavior
            secret = None
    except ProfileLoadError:
        log.exception(f"Failed to load profile '{args.profile}'")
        raise
    except Exception as e:  # noqa: BLE001 — get_secret may raise any exception
        log.debug(f"No secret configuration found, using config file only: {e}")
        secret = None

    if secret is None:
        # Try legacy get_secret approach for backward compatibility
        legacy_key = config.get("MAILCONFIG", "")
        if legacy_key:
            try:
                secret = get_secret(legacy_key)
                if secret is None:
                    log.warning("No secret configuration found")
                    secret = {}
            except Exception as e:  # noqa: BLE001
                log.debug(f"No secret configuration found, using config file only: {e}")
                secret = {}
        else:
            secret = {}

    config = {**secret, **config}
    for k, v in vars(args).items():
        if v is not None or k not in config:
            config.update({k: v})
    return config


def _prepare_message_body(param: Any, config: dict[str, Any], files: list[str]) -> Any:
    """Populate param.message from the default template when not already set."""
    body_txt = param.body if param.body else ""
    param.newsletter_name = ""
    param = get_newsletter_name(files, param)
    if not param.message:
        param.message = config["default_message"]
        param.message = param.message.replace("${newsletter_name}", param.newsletter_name)
        param.message = param.message.replace("${body}", body_txt)
    return param


def _post_send_cleanup(service: Any, google_drive_files: list[Any]) -> None:
    """Mark processed Google Drive files as published and clear the local input folder."""
    for f in google_drive_files:
        gd.rename_file(service, f["id"], f"published_{f['name']}")
    for f in glob("input/*.*"):
        os.remove(f)


def process_profile(args: Any) -> str:
    """
    Processes the user profile to configure and send a mailing task with attachments. The function
    integrates configurations, manages secrets, processes attachments, and dynamically generates
    and sends the mailing.

    :param args: The argparse.Namespace object containing the configurations and command-line
        arguments required for the mailing process.
    :return: A string indicating the success or failure of the process. Returns "OK" if the
        mailing was successfully sent in normal mode, "OK_TEST" if it was successfully sent
        in test mode, and "Error" otherwise.
    """
    config = _load_config_with_secrets(args)
    param = Dict2Class(config)

    if not check_mandatory_param(param):
        return "Error"

    files, service, google_drive_files = process_attachments(param, config)
    param.file = files
    param = _prepare_message_body(param, config, files)

    if not param.subject:
        log.error("No subject given - use -s 'some subject' argument")
        return "Error"

    if "password" not in config and hasattr(param, "smtp_host"):
        config["password"] = getpass("Enter mail user's password")

    if param.test:
        param.filter = param.filter_test

    # T036, T037: Use session-active filter if provided (from editor dialog)
    if hasattr(args, "session_filter") and isinstance(args.session_filter, dict):
        param.filter = args.session_filter

    cancel_event = _get_cancel_event(args)
    if cancel_event is not None:
        param.cancel_event = cancel_event

    if getattr(param, "spam_check", False) and not run_pre_send_spam_check(param):
        return "Error"

    mailing_result = generate_mailing(param)
    if mailing_result == "CANCELLED":
        return "CANCELLED"
    if mailing_result == "OK":
        if param.test:
            log.info("Test mode: mailing sent successfully.")
            return "OK_TEST"
        _post_send_cleanup(service, google_drive_files)
        return "OK"
    return "Error"


def _check_common_params(param: Any) -> bool:
    """Return False and log errors for any missing common mandatory parameters."""
    ret = True
    for p in ("sender", "sendername"):
        if not hasattr(param, p) or getattr(param, p) is None:
            log.error(f"{p.replace('_', ' ').capitalize()} is mandatory")
            ret = False
    return ret


def _check_data_source(param: Any) -> bool:
    """Return False if neither a database path nor a (SA + sheetid) pair is configured."""
    if not hasattr(param, "database") and not (hasattr(param, "sa") and hasattr(param, "sheetid")):
        log.error("Database path or (Service Account (SA) and SheetID) is mandatory")
        return False
    return True


def _check_smtp_imap_params(param: Any) -> bool:
    """Return False and log errors for missing SMTP/IMAP mandatory parameters."""
    required = [
        "smtp_port",
        "imap_host",
        "imap_port",
        "username",
        "password",
        "sent_folder",
    ]
    ret = True
    for p in required:
        if not hasattr(param, p) or getattr(param, p) is None:
            log.error(f"{p.replace('_', ' ').upper()} is mandatory for SMTP/IMAP mode")
            ret = False
    return ret


def _check_gmail_params(param: Any) -> bool:
    """Return False and log errors for missing Gmail mandatory parameters."""
    ret = True
    for p in ("token_file", "scopes", "credentials_id"):
        if not hasattr(param, p) or getattr(param, p) is None:
            log.error(f"{p.replace('_', ' ').capitalize()} is mandatory for Gmail mode")
            ret = False
    return ret


def check_mandatory_param(param: Any) -> bool:
    """
    Validates that all mandatory parameters are present and correctly configured.

    This function ensures that required parameters for mailing operations are
    set and valid before proceeding with the mailing process. It checks for:

    - **Common Parameters**: subject, sender, sendername, message.
    - **Data Source**: either a CSV database path or (Google Service Account and Sheet ID).
    - **Mailing Method**:
        - *SMTP/IMAP mode*: smtp_host, smtp_port, imap_host, imap_port, username, password, sent_folder.
        - *Gmail mode*: token_file, scopes, credentials_id.

    :param param: An object containing configuration parameters.
    :type param: Dict2Class
    :return: True if all mandatory parameters are present, False otherwise.
    :rtype: bool
    """
    common_ok = _check_common_params(param)
    data_ok = _check_data_source(param)
    method_ok = _check_smtp_imap_params(param) if hasattr(param, "smtp_host") else _check_gmail_params(param)
    ret = common_ok and data_ok and method_ok

    if not ret:
        log.critical("Please check and update your configuration file")

    return ret


def setup_argparse() -> argparse.Namespace:
    """
    Sets up and parses command-line arguments for a mailing utility.

    This function configures an argument parser with various command-line options
    to customize email sending behavior. The options include mail subject, body,
    attachments, database indices, test mode, verbosity, and other configurations
    for controlling email sending and processing.

    :return: Parsed arguments from the command line
    :rtype: argparse.Namespace

    Options:
        - -cfg, --config: Path to the configuration file (default: User Home folder).
        - -s, --subject: Subject of the mail (default: None).
        - -m, --message: Text message of the mail (default: an empty string).
        - file: A list of files to attach to the mail (default: []).
        - -t, --test: Test mode flag; sends only to a tester group (default: False).
        - -v, --verbose: Flag to increase output verbosity (default: False).
        - -x, --doNotSend: Flag to disable mail sending (default: False).
        - -db, --database: Database path (default: None).
        - -f, --from_index: Starting index in the database (default: None).
        - -to, --to_index: Stopping index in the database (default: None).
        - -w, --wait: Waiting time in minutes before restarting mail sending
          (default: None).
        - --selected: Flag to send only selected mail (default: False).
        - --body: Specifies the email body (default: None).
        - -mh, --max-mails-per-hour: Maximum emails to send per hour (default:
          1000).
        - -na, --max_addr_per_mail: Maximum number of addresses per mail (default:
          50).
        - -p, --pause: Pause duration in seconds between operations (default: 3).
        - --md2html: Flag to convert input Markdown file to embedded HTML (default: False).
        - --keep-html: Flag to keep the generated HTML file (default: False).
        - --profile: Specifies the mail profile to use (default: None).
    """
    parser = argparse.ArgumentParser()
    parser.add_argument("-cfg", "--config", help="path to the config file", default=None)
    parser.add_argument("-s", "--subject", help="Subject of the mail")
    parser.add_argument("-m", "--message", help="Text message of the mail", default="")
    parser.add_argument("file", nargs="*", help="files to attach to the mail")
    parser.add_argument(
        "-t",
        "--test",
        action="store_true",
        help="test mode - send only to the tester group",
    )
    parser.add_argument("-v", "--verbose", help="increase output verbosity", action="store_true")
    parser.add_argument("-x", "--doNotSend", action="store_true", help="Do not send any mail")
    parser.add_argument("-db", "--database", help="database path")
    parser.add_argument("-f", "--from_index", help="Starting index in the database", default=None)
    parser.add_argument("-to", "--to_index", help="Stopping index in the database", default=None)
    parser.add_argument("-w", "--wait", help="Wait x minutes before restarting sending mail", type=int)
    parser.add_argument("--selected", action="store_true", help="Only send selected mail", default=False)
    parser.add_argument("--body")
    parser.add_argument("-mh", "--max-mails-per-hour", default=1000, type=int)
    parser.add_argument("-na", "--max_addr_per_mail", default=50, type=int)
    parser.add_argument("-p", "--pause", default=3, type=int)
    parser.add_argument("--profile", help="mail profile", default="default")
    parser.add_argument("--md2html", action="store_true", help="convert md file to html & exit")
    parser.add_argument("--keep-html", action="store_true", help="keep the generated html file")
    parser.add_argument(
        "--spam-check",
        action="store_true",
        help="check spam risk before sending; stops on failure (add -x for the report only)",
    )
    parser.add_argument(
        "--spam-remote",
        action="store_true",
        help="when spamc is not installed, score with Postmark's hosted SpamAssassin (sends the content to Postmark)",
    )
    parser.add_argument("--force", action="store_true", help="send even when the spam check fails")
    return parser.parse_args()


def main() -> int:
    """
    Changes the current working directory to the directory of the executing file, parses
    command-line arguments, and loads configuration settings from a YAML file. Based on
    the specified profile in the arguments, it processes the respective profile logic.

    :return: None
    """
    if hasattr(sys, "frozen"):
        application_path = os.path.dirname(sys.executable)
    else:
        application_path = os.path.dirname(__file__)

    os.chdir(os.path.abspath(application_path))
    args = setup_argparse()
    args.conf = None
    if args.config:
        with open(args.config) as config_file:
            args.conf = yaml.safe_load(config_file)
    else:
        log.debug(get_default_config_path())
        with open(get_default_config_path()) as config_file:
            args.conf = yaml.safe_load(config_file)
    if args.conf is None:
        log.critical("No configuration file found")
        return -1

    if args.md2html and args.file[0].endswith(".md"):
        md2html(args.file[0], "../css/styles.css")
        file = args.file[0].replace(".md", ".html")
        make_html_images_inline(file, file)
        return -1

    if args.profile:
        return 0 if process_profile(args) in ("OK", "OK_TEST") else -1
    else:
        log.critical("No profile specified")
        return -1


if __name__ == "__main__":
    sys.exit(main())
