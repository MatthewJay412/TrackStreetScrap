"""
TrackStreet -> Tableau sync.

Logs into TrackStreet, downloads a per-brand pricing/violation export for
each configured brand, combines them into one file, and writes it
atomically to the fixed path Tableau refreshes from.

Run manually to test:
    python trackstreet_sync.py

Run for debugging (visible browser window):
    set HEADLESS=false in .env, then run manually and watch it work.

Designed to be triggered unattended via Windows Task Scheduler -- see
README.md for setup steps. Every meaningful step is logged to
logs/trackstreet_sync.log, and failures trigger an email alert (if
SMTP_HOST / ALERT_TO are set in .env) so a bad run doesn't fail silently.

Exit codes (visible in Task Scheduler's "Last Run Result" column):
    0 = full success, all brands exported and combined
    1 = hard failure (bad config, login failed, or all exports failed)
    2 = partial success -- file was written, but 1+ brands were skipped
    3 = skipped -- another run was already in progress
    4 = file was written, but publishing it to Tableau Cloud failed
        (see logs/tableau_publish.log)
"""

import atexit
import email
import email.policy
import html
import imaplib
import logging
import logging.handlers
import re
import smtplib
import sys
import time
import traceback
from datetime import datetime
from email.mime.text import MIMEText
from pathlib import Path


import pandas as pd
from playwright.sync_api import sync_playwright

import config
import tableau_publish

logger = logging.getLogger("trackstreet_sync")


# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
def setup_logging():
    config.LOG_DIR.mkdir(parents=True, exist_ok=True)
    logger.setLevel(logging.INFO)

    if logger.handlers:
        return  # already configured -- avoid duplicate/stacked log lines if run() is ever called twice in-process

    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", "%Y-%m-%d %H:%M:%S")

    file_handler = logging.handlers.RotatingFileHandler(
        config.LOG_DIR / "trackstreet_sync.log", maxBytes=2_000_000, backupCount=5
    )
    file_handler.setFormatter(fmt)
    logger.addHandler(file_handler)

    console_handler = logging.StreamHandler(sys.stdout)
    console_handler.setFormatter(fmt)
    logger.addHandler(console_handler)


# ---------------------------------------------------------------------------
# Email alerting
# ---------------------------------------------------------------------------
def send_alert(subject: str, body: str):
    if not config.SMTP_HOST or not config.ALERT_TO:
        logger.warning("SMTP_HOST / ALERT_TO not configured -- skipping email alert.")
        return
    try:
        msg = MIMEText(body)
        msg["Subject"] = f"[TrackStreet Sync] {subject}"
        msg["From"] = config.ALERT_FROM
        msg["To"] = ", ".join(config.ALERT_TO)

        # Port 465 is implicit SSL (connection is encrypted from the start);
        # anything else uses plain SMTP, optionally upgraded via STARTTLS.
        server_cls = smtplib.SMTP_SSL if config.SMTP_PORT == 465 else smtplib.SMTP
        with server_cls(config.SMTP_HOST, config.SMTP_PORT, timeout=30) as server:
            if config.SMTP_USE_TLS and config.SMTP_PORT != 465:
                server.starttls()
            if config.SMTP_USER:
                server.login(config.SMTP_USER, config.SMTP_PASSWORD)
            server.sendmail(config.ALERT_FROM, config.ALERT_TO, msg.as_string())
        logger.info("Alert email sent: %s", subject)
    except Exception:
        # A broken mail server shouldn't crash the error-handling path itself.
        logger.error("Failed to send alert email:\n%s", traceback.format_exc())


def tail_log(n_lines: int = 40) -> str:
    log_file = config.LOG_DIR / "trackstreet_sync.log"
    if not log_file.exists():
        return "(no log file found)"
    lines = log_file.read_text(encoding="utf-8", errors="replace").splitlines()
    return "\n".join(lines[-n_lines:])


# ---------------------------------------------------------------------------
# Retry helper
# ---------------------------------------------------------------------------
class VerificationError(Exception):
    """The two-factor code step failed. Deliberately NOT retried by
    with_retries(): each login retry would submit up to another
    VERIFY_MAX_ATTEMPTS codes, and enough wrong codes can lock the
    TrackStreet account -- far worse than one failed run."""


def with_retries(fn, *args, what: str, **kwargs):
    last_exc = None
    for attempt in range(1, config.MAX_RETRIES + 2):  # +1 for the initial try
        try:
            return fn(*args, **kwargs)
        except VerificationError:
            raise  # see VerificationError -- retrying would burn more codes
        except Exception as exc:
            last_exc = exc
            logger.warning("%s failed (attempt %d): %s", what, attempt, exc)
            if attempt <= config.MAX_RETRIES:
                time.sleep(config.RETRY_DELAY_SEC)
    raise last_exc


# ---------------------------------------------------------------------------
# Playwright steps
# ---------------------------------------------------------------------------
def login(page):
    logger.info("Navigating to TrackStreet login page")
    # Any verification email received before this moment can't belong to
    # this login -- see wait_for_verification_code().
    code_requested_at = time.time()
    page.goto(config.TRACKSTREET_URL, timeout=config.NAV_TIMEOUT_MS)

    try:
        # Short timeout here on purpose: if the persistent profile already
        # has a valid session (common after the first successful run),
        # these fields won't exist at all -- fail fast instead of waiting
        # out the full NAV_TIMEOUT_MS for something that'll never appear.
        page.fill("#email", config.TRACKSTREET_EMAIL, timeout=5000)
        page.fill("#password", config.TRACKSTREET_PASSWORD, timeout=5000)
        # Pressing Enter submits most login forms, including typical Element
        # UI ones. If TrackStreet's doesn't respond to Enter, replace this
        # with a click on the real submit button, e.g.:
        #   page.click('button:has-text("Log In")')
        code_requested_at = time.time()
        page.press("#password", "Enter")
    except Exception:
        logger.info("Login fields not found -- likely already logged in from a saved session")

    # "Reporting" only appears once actually logged in -- confirmed via
    # debug_explore.py, replaces the earlier placeholder. TrackStreet may
    # instead stop on its "Verify your identity" page, so wait for
    # whichever of the two shows up first.
    reporting = page.get_by_role("button", name="Reporting")
    verify_page = page.get_by_text(re.compile(r"verify\s+your\s+identity", re.I))
    reporting.or_(verify_page).first.wait_for(timeout=config.NAV_TIMEOUT_MS)

    if verify_page.first.is_visible():
        try:
            complete_verification(page, code_requested_at)
        except VerificationError:
            raise
        except Exception as exc:
            # Any other failure mid-verification (a selector timing out,
            # etc.) must not be retried either -- same lockout reasoning.
            raise VerificationError(f"Verification step failed: {exc}") from exc

    logger.info("Login successful")


# ---------------------------------------------------------------------------
# Two-factor verification (code read from Gmail over IMAP)
# ---------------------------------------------------------------------------
# Email body reads: "Your two-factor authentication code is: 682644"
VERIFY_CODE_PATTERN = re.compile(r"two-factor authentication code is:?\s*(\d{4,8})", re.I)
VERIFY_EMAIL_SUBJECT = "TrackStreet Verification Code"

# Tolerance for the PC's clock and Gmail's disagreeing slightly, so a code
# that arrives a few seconds "before" we asked for it isn't ignored.
CLOCK_SKEW_SEC = 30


def _email_text(raw: bytes) -> str:
    """Subject plus every text part of an email, with HTML tags stripped,
    so the code pattern matches whether TrackStreet sends plain or HTML."""
    msg = email.message_from_bytes(raw, policy=email.policy.default)
    chunks = [str(msg["Subject"] or "")]
    for part in msg.walk():
        if part.get_content_maintype() == "text":
            try:
                chunks.append(part.get_content())
            except Exception:
                pass  # an undecodable part shouldn't hide a readable one
    text = re.sub(r"<[^>]+>", " ", " ".join(chunks))
    return html.unescape(text)


def newest_verification_code(imap, newer_than: float):
    """Return (received_epoch, code) for the most recent TrackStreet
    verification email received after `newer_than`, or None."""
    # Re-selecting on every poll is what makes Gmail show newly arrived
    # mail. readonly=True so the script never marks anything read/deleted.
    imap.select(config.IMAP_FOLDER, readonly=True)
    # IMAP's SINCE only filters by whole day, so go back a day to be safe
    # around midnight; the precise time check happens below.
    since = datetime.fromtimestamp(newer_than - 86400).strftime("%d-%b-%Y")
    status, data = imap.search(None, "SUBJECT", f'"{VERIFY_EMAIL_SUBJECT}"', "SINCE", since)
    if status != "OK" or not data or not data[0]:
        return None

    newest = None
    for num in data[0].split():
        status, parts = imap.fetch(num, "(INTERNALDATE BODY.PEEK[])")
        if status != "OK" or not parts or not isinstance(parts[0], tuple):
            continue
        header, raw = parts[0]
        # INTERNALDATE = when Gmail received it, which is more trustworthy
        # than the sender-supplied Date header.
        received_tuple = imaplib.Internaldate2tuple(header)
        if received_tuple is None:
            continue
        received = time.mktime(received_tuple)
        if received < newer_than - CLOCK_SKEW_SEC:
            continue  # left over from an earlier login -- expired/superseded
        match = VERIFY_CODE_PATTERN.search(_email_text(raw))
        if match and (newest is None or received > newest[0]):
            newest = (received, match.group(1))
    return newest


def wait_for_verification_code(newer_than: float, exclude: set):
    """Poll Gmail until a verification email newer than `newer_than` shows
    up, and return its code -- or None after VERIFY_EMAIL_WAIT_SEC.

    Only the single newest email is considered. If its code is in `exclude`
    (already tried and rejected), keep waiting for a newer one rather than
    falling back to an older code, which TrackStreet will have superseded."""
    deadline = time.time() + config.VERIFY_EMAIL_WAIT_SEC
    try:
        with imaplib.IMAP4_SSL(config.IMAP_HOST, timeout=30) as imap:
            imap.login(config.GMAIL_ADDRESS, config.GMAIL_APP_PASSWORD)
            while True:
                found = newest_verification_code(imap, newer_than)
                if found and found[1] not in exclude:
                    received, code = found
                    logger.info(
                        "Found verification code in email received %s",
                        datetime.fromtimestamp(received).strftime("%Y-%m-%d %H:%M:%S"),
                    )
                    return code
                if time.time() >= deadline:
                    return None
                time.sleep(5)
    except imaplib.IMAP4.error as exc:
        raise VerificationError(
            f"Gmail rejected the IMAP login ({exc}). Check GMAIL_ADDRESS and that "
            f"GMAIL_APP_PASSWORD is a Google App Password, not the normal password."
        ) from exc
    except OSError as exc:
        raise VerificationError(
            f"Could not reach {config.IMAP_HOST} ({exc}) -- a firewall/proxy may be "
            f"blocking IMAP (port 993)."
        ) from exc


def _tick_remember_device(page):
    """Tick "Remember this device for N days" so verification isn't needed
    on every run. Matches only "remember this device" since the number of
    days in the label varies. Not fatal if it fails -- the code still logs
    in, verification just comes back sooner."""
    pattern = re.compile(r"remember\s+this\s+device", re.I)
    try:
        try:
            page.get_by_label(pattern).check(timeout=5000)
        except Exception:
            # Styled checkboxes often hide the real <input>; clicking the
            # label text toggles it the same way a person would.
            page.get_by_text(pattern).click(timeout=5000)
    except Exception as exc:
        logger.warning("Could not tick 'Remember this device' -- continuing anyway: %s", exc)


def complete_verification(page, code_requested_at: float):
    logger.info("TrackStreet is asking for a verification code -- reading it from Gmail")
    if not config.GMAIL_ADDRESS or not config.GMAIL_APP_PASSWORD:
        raise VerificationError(
            "TrackStreet asked for a verification code, but GMAIL_ADDRESS / "
            "GMAIL_APP_PASSWORD aren't set in .env, so it can't be read automatically."
        )

    code_box = page.get_by_label(re.compile(r"verification\s+code", re.I)).or_(
        # Fallback if the label isn't wired to the input: it's the only
        # text box on that page.
        page.locator("input[type='text']:visible, input[type='tel']:visible, "
                     "input[type='number']:visible, input:not([type]):visible")
    ).first
    log_in_button = page.get_by_role("button", name=re.compile(r"^\s*log\s*in\s*$", re.I))
    resend_button = page.get_by_role("button", name=re.compile(r"resend", re.I))
    reporting = page.get_by_role("button", name="Reporting")

    def request_new_code():
        nonlocal code_requested_at
        code_requested_at = time.time()
        resend_button.click()

    tried = set()
    for attempt in range(1, config.VERIFY_MAX_ATTEMPTS + 1):
        code = wait_for_verification_code(code_requested_at, exclude=tried)
        if code is None:
            logger.warning(
                "No new verification email within %ds (attempt %d of %d)",
                config.VERIFY_EMAIL_WAIT_SEC, attempt, config.VERIFY_MAX_ATTEMPTS,
            )
            if attempt < config.VERIFY_MAX_ATTEMPTS:
                logger.info("Clicking Resend Code")
                request_new_code()
            continue

        tried.add(code)
        logger.info("Entering verification code (attempt %d of %d)", attempt, config.VERIFY_MAX_ATTEMPTS)
        code_box.fill(code)
        _tick_remember_device(page)
        log_in_button.click()

        try:
            reporting.wait_for(timeout=config.NAV_TIMEOUT_MS)
            logger.info("Verification code accepted")
            return
        except Exception:
            pass

        if not resend_button.is_visible():
            raise VerificationError(
                "Submitted a verification code and landed on an unexpected page "
                "(neither logged in nor back on the verification page)."
            )
        logger.warning("Verification code was not accepted (attempt %d of %d)",
                       attempt, config.VERIFY_MAX_ATTEMPTS)
        if attempt < config.VERIFY_MAX_ATTEMPTS:
            # The rejected code is now useless, so ask for a fresh one
            # straight away instead of waiting out the inbox poll first.
            logger.info("Clicking Resend Code")
            request_new_code()

    raise VerificationError(
        f"Could not get past TrackStreet's verification page after "
        f"{config.VERIFY_MAX_ATTEMPTS} attempt(s) -- stopped there to avoid "
        f"locking the account."
    )


def dismiss_cookie_banner(page):
    """Close TrackStreet's HubSpot cookie-consent banner if it's showing.
    It covers the page and swallows clicks ("intercepts pointer events"),
    and it comes back whenever the browser profile is new -- e.g. right
    after device verification on a fresh profile. Accepting it once is
    remembered in the persistent profile, so this is normally a no-op."""
    banner = page.locator("#hs-eu-cookie-confirmation")
    try:
        if not banner.is_visible():
            return
        logger.info("Dismissing cookie consent banner")
        page.locator("#hs-eu-confirmation-button").click(timeout=5000)
        banner.wait_for(state="hidden", timeout=5000)
    except Exception as exc:
        # Button missing/renamed: the banner is only an overlay, so taking
        # it off the page unblocks clicks just the same.
        logger.warning("Couldn't click the cookie banner's button (%s) -- removing it instead", exc)
        page.evaluate("document.getElementById('hs-eu-cookie-confirmation')?.remove()")


def navigate_to_reports(page):
    logger.info("Navigating to Market Reports > All Crawls")
    dismiss_cookie_banner(page)
    page.get_by_role("button", name="Reporting").click()
    page.get_by_role("button", name="Market Reports", exact=True).click()
    page.get_by_title("All Crawls").click()  # "All Crawls" is a report page, not a time filter

    logger.info("Setting time window to Last Crawl")
    page.get_by_role("button", name="Filters").click()
    page.get_by_role("button", name="Time Window", exact=True).click()
    page.get_by_label("Last Crawl").get_by_text("Last Crawl").click()
    # NOTE: this was already set to "Last Crawl" when captured, so it's
    # unconfirmed whether TrackStreet needs a separate "Apply"/"Save" click
    # after selecting it. Watch for this during the first real test run --
    # if the exported data doesn't reflect the filter, that's the likely
    # cause, and the fix is one more .click() added right here.


def _safe_filename(text: str) -> str:
    """Turn a brand name into something safe to use as a filename (brand
    names like 'Elkay Inc.' end in a period, which Windows dislikes)."""
    return re.sub(r'[<>:"/\\|?*]', "_", text).rstrip(". ")


def export_brand(page, brand_name: str) -> Path:
    logger.info("Switching to brand: %s", brand_name)
    # The banner script loads asynchronously, so it can pop up after
    # navigate_to_reports() already checked for it.
    dismiss_cookie_banner(page)
    # The button's own label changes to reflect whichever brand is
    # CURRENTLY selected ("Brand: Elkay Inc.", then later "Brand: World
    # Dryer", etc.) -- matching just the "Brand:" prefix means this one
    # selector keeps working no matter which brand came before it.
    page.get_by_role("button", name=re.compile(r"^Brand:")).click()
    page.get_by_role("option", name=brand_name, exact=True).click()

    # Confirm the switch registered -- the button relabels itself to the
    # brand now selected. This is a correctness check, NOT a settle wait.
    page.get_by_role("button", name=f"Brand: {brand_name}").wait_for(timeout=config.NAV_TIMEOUT_MS)

    # DO NOT add a "wait for the page to settle" pause here. It is the
    # obvious-looking fix for the first export click failing every time,
    # and it makes things much worse:
    #
    # Waiting (label + networkidle + ~5s) does make the FIRST click produce
    # a real download -- and Edge then hard-crashes 1-2.5s later, mid-
    # download, taking the whole run with it. Reproduced repeatedly, with
    # process exit codes 0xC0000005 (access violation) and 0x80000003
    # (breakpoint). The crash is intermittent but frequent, and it happens
    # whether or not we touch the Download object, so it cannot be dodged
    # by handling the download differently.
    #
    # The two-click behaviour below is load-bearing: click 1 appears to
    # kick off CSV generation server-side and legitimately returns no file,
    # click 2 collects the finished one. Letting click 1 do both is what
    # destabilises Edge. So the "failed" first click is normal and expected
    # -- it costs ~10s per brand and the run completes 4/4 with it.

    def open_menu_and_click_export():
        # Opens the "..." menu above the results table. This selector is
        # positional, not name/role-based -- the button itself has no
        # accessible label (icon only). It's the LEAST confident selector
        # in this whole script; if something breaks after a TrackStreet UI
        # change, re-check this exact spot first with debug_explore.py.
        page.locator(".relative.flex > div:nth-child(2)").first.click()
        page.get_by_role("menuitem", name="Export as CSV").click()

    logger.info("Triggering export for brand: %s", brand_name)
    # Confirmed via testing: TrackStreet's export sometimes needs more than
    # one click to actually start a real download, and the exact number
    # isn't consistent from brand to brand (usually 2, sometimes more).
    # IMPORTANT: also observed a mid-run forced logout during testing,
    # coinciding with repeated clicks happening in quick succession -- very
    # plausibly TrackStreet's own security response to what looks like
    # automated/abusive traffic. So this waits patiently and generously
    # between attempts on purpose, rather than clicking as fast as possible.
    downloads = []
    handler = lambda d: downloads.append(d)
    # Listen on the CONTEXT rather than the page: TrackStreet opens a blank
    # tab as part of the export, so a download won't always be attributed to
    # the page we clicked on. Context-level catches it either way.
    context = page.context
    context.on("download", handler)
    try:
        max_clicks = 4
        for click_num in range(1, max_clicks + 1):
            open_menu_and_click_export()
            # Plain time.sleep, not page.wait_for_timeout: the download can
            # land mid-sleep and take the serving tab down with it, and a
            # page.* call would then raise and throw away an export that
            # actually succeeded. time.sleep can't fail that way.
            for _ in range(10):  # poll every 1s, up to 10s per click
                if downloads:
                    break
                time.sleep(1)
            if downloads:
                logger.info("Download started after %d click(s) for %s", click_num, brand_name)
                break
            if click_num < max_clicks:
                time.sleep(3)  # extra breathing room before trying again
        else:
            raise TimeoutError(f"No download started for {brand_name} after {max_clicks} clicks")
        download = downloads[0]
        logger.info("Filename: %s", download.suggested_filename)

        # Leave the download strictly alone while Edge finishes writing it.
        # Reading it too early (.path() or .save_as()) crashes the browser
        # process with an access violation -- see DOWNLOAD_SETTLE_SEC in
        # config.py before shortening or removing this.
        time.sleep(config.DOWNLOAD_SETTLE_SEC)

        # .path() blocks until the download is complete, so reaching the
        # next line means the bytes are all there.
        logger.info("Download complete: %s", download.path())

        config.DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)
        suffix = Path(download.suggested_filename).suffix or ".csv"
        dest = config.DOWNLOAD_DIR / f"{_safe_filename(brand_name)}{suffix}"
        download.save_as(dest)
        logger.info("Saved %s export to %s", brand_name, dest)
    finally:
        context.remove_listener("download", handler)
    return dest


def screenshot_on_failure(page, label: str):
    # A dead browser can't be photographed. Say so in one line instead of
    # dumping a Playwright traceback that buries the actual failure above it.
    if page.is_closed():
        logger.warning("Skipping %s screenshot -- browser is already closed.", label)
        return
    try:
        config.SCREENSHOT_DIR.mkdir(parents=True, exist_ok=True)
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        path = config.SCREENSHOT_DIR / f"{label}_{ts}.png"
        page.screenshot(path=str(path), full_page=True)
        logger.info("Saved failure screenshot to %s", path)
    except Exception:
        logger.error("Could not capture failure screenshot:\n%s", traceback.format_exc())


# ---------------------------------------------------------------------------
# Data handling
# ---------------------------------------------------------------------------
def load_export(path: Path, brand_name: str) -> pd.DataFrame:
    # Force ID-like columns to stay text. Without this, pandas auto-detects
    # UPC as a number and silently drops any leading zero -- confirmed via
    # testing that this actually happens with real TrackStreet exports.
    # extra columns in this dict beyond what's in a given file are ignored
    # by pandas, so this is safe even if a brand's export is missing one.
    id_columns = {
        "UPC": str, "SKU": str, "Website URL ID": str, "Website Item Number": str,
    }

    if path.suffix.lower() == ".csv":
        # utf-8-sig transparently strips a UTF-8 BOM if TrackStreet's export
        # includes one (common from browser-triggered CSV exports), and
        # behaves like plain utf-8 if it doesn't -- safe either way.
        df = pd.read_csv(path, encoding="utf-8-sig", dtype=id_columns)
    elif path.suffix.lower() in (".xlsx", ".xls"):
        df = pd.read_excel(path, dtype=id_columns)
    else:
        raise ValueError(f"Unrecognized export file type: {path}")

    if df.empty:
        logger.warning("Export for %s has 0 rows -- check for an upstream issue.", brand_name)

    if len(df.columns) <= 1:
        logger.warning(
            "%s export parsed into only %d column(s) -- it may not be comma-delimited "
            "as expected. Check %s directly before trusting this run's output.",
            brand_name, len(df.columns), path,
        )

    df.insert(0, "Brand", brand_name)
    return df


def combine_exports(paths_by_brand: dict) -> pd.DataFrame:
    frames = []
    column_sets = {}
    for brand, path in paths_by_brand.items():
        df = load_export(path, brand)
        frames.append(df)
        column_sets[brand] = set(df.columns) - {"Brand"}

    # If one brand's export has different columns than the others (a filter
    # setting, a permissions difference, etc.), pd.concat below will still
    # "succeed" by filling the gaps with NaN -- log it so that shows up
    # here instead of as an unexplained gap in Tableau weeks from now.
    reference_brand, reference_cols = next(iter(column_sets.items()))
    for brand, cols in column_sets.items():
        if cols != reference_cols:
            logger.warning(
                "Column mismatch: %s vs %s -- missing: %s, extra: %s",
                brand, reference_brand,
                sorted(reference_cols - cols) or "none",
                sorted(cols - reference_cols) or "none",
            )

    combined = pd.concat(frames, ignore_index=True, sort=False)
    logger.info("Combined %d brand export(s) into %d total rows", len(frames), len(combined))
    return combined


def _log_unparsed(col: str, before: pd.Series, after: pd.Series):
    """Log values that were present before a conversion and came out blank
    after it -- real data we couldn't parse, now a silent gap in Tableau.

    Coercing rather than raising is deliberate: this step runs after every
    brand has already been exported, so letting one bad cell abort the run
    throws away all of that work for nothing. But a conversion that quietly
    drops data is worse than one that fails loudly, so anything lost here
    has to show up in the log."""
    lost = before.notna() & after.isna()
    if not lost.any():
        return
    examples = before[lost].astype(str).unique()[:5]
    logger.warning(
        "%s: %d value(s) did not match the expected format and were left "
        "blank. Examples: %s", col, int(lost.sum()), ", ".join(repr(e) for e in examples),
    )


def _as_text(series: pd.Series) -> pd.Series:
    """Get a string-dtype view of a column so the .str accessor is always
    usable. Needed because a column that arrives entirely empty (a brand
    with no rows for it) is inferred as float64, and .str on a float column
    raises AttributeError -- which used to take the whole run down."""
    return series.astype("string")


def clean_dataframe(df: pd.DataFrame) -> pd.DataFrame:
    """Clean up known TrackStreet export quirks before writing to Tableau's
    data source. Every transformation here was confirmed against the full
    contents of real downloaded files (all rows, all 4 brands), not a
    sample -- see project notes for how each was verified.

    That verification describes the exports as they looked when captured,
    not a guarantee about future ones, so each step below coerces what it
    can't parse and logs it instead of raising."""
    df = df.copy()

    # "$1,234.56" (text) -> 1234.56 (float). Every value in both columns
    # matched this format across all 4 brands when checked.
    for col in ("MAP", "Offer Price"):
        if col in df.columns:
            # Blank-after-stripping counts as legitimately missing, not as
            # a parse failure -- so it isn't warned about below. Only a
            # non-empty value we couldn't read is worth anyone's attention.
            cleaned = (
                _as_text(df[col]).str.replace("$", "", regex=False)
                                 .str.replace(",", "", regex=False)
                                 .str.strip()
                                 .replace("", pd.NA)
            )
            # .astype(object) first: to_numeric returns plain float64/NaN
            # that way, rather than pandas' nullable Float64, keeping the
            # column's dtype the same as it has always been downstream.
            after = pd.to_numeric(cleaned.astype(object), errors="coerce")
            _log_unparsed(col, cleaned, after)
            df[col] = after

    # "09/09/2026 12:59 PM UTC" (text) -> real datetime. Every value
    # matched this format when checked.
    if "Date/Time" in df.columns:
        before = _as_text(df["Date/Time"]).str.strip().replace("", pd.NA)
        after = pd.to_datetime(before, format="%m/%d/%Y %I:%M %p UTC", errors="coerce")
        _log_unparsed("Date/Time", before, after)
        df["Date/Time"] = after

    # "Yes" / blank -> real True/False. No third value appeared in any of
    # these columns when checked -- if one ever does, it would otherwise be
    # silently folded into False, so warn before doing exactly that.
    for col in ("Buy Box Winner", "Has Amazon Discount", "Out of Stock", "Price In Cart"):
        if col in df.columns:
            values = _as_text(df[col]).str.strip()
            unexpected = values[values.notna() & ~values.isin(["Yes", ""])].unique()
            if len(unexpected):
                logger.warning(
                    "%s: unexpected value(s) treated as False: %s",
                    col, ", ".join(repr(v) for v in unexpected[:5]),
                )
            df[col] = (values == "Yes").fillna(False).astype(bool)

    # Pad back to the standard 12 digits. Confirmed: Zurn has 99 rows
    # missing a leading zero in TrackStreet's own raw export (not
    # something our pipeline introduced) -- this fixes those without
    # needing to know which specific rows they are.
    if "UPC" in df.columns:
        padded = _as_text(df["UPC"]).str.strip().str.zfill(12)
        # zfill only pads, it never truncates or validates, so anything
        # that isn't 12 digits afterwards (a 13-digit EAN, a stray letter,
        # a float that picked up a ".0") came in malformed. Left as-is --
        # dropping a row here would hide it -- but flagged.
        malformed = padded[padded.notna() & ~padded.str.fullmatch(r"\d{12}")]
        if len(malformed):
            logger.warning(
                "UPC: %d value(s) are not 12 digits after padding and were left "
                "unchanged. Examples: %s",
                len(malformed), ", ".join(repr(v) for v in malformed.unique()[:5]),
            )
        df["UPC"] = padded

    # Known typo in TrackStreet's own product data, confirmed by eye:
    # "Elkey" should be "Elkay".
    if "Product Title" in df.columns:
        df["Product Title"] = _as_text(df["Product Title"]).str.replace(
            "Elkey", "Elkay", regex=False
        )

    return df


def write_output_atomically(df: pd.DataFrame):
    config.OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    tmp_path = config.OUTPUT_PATH.with_suffix(config.OUTPUT_PATH.suffix + ".tmp")
    df.to_csv(tmp_path, index=False)
    # Path.replace() (os.replace) -- NOT shutil.move(). shutil.move() tries
    # os.rename() first, and on Windows os.rename() raises FileExistsError
    # when the destination already exists (unlike POSIX), so it would fall
    # back to a non-atomic copy+delete on every run after the first -- the
    # exact partial-read risk this write-to-temp-then-swap pattern exists
    # to prevent. os.replace() is atomic on both Windows and POSIX.
    tmp_path.replace(config.OUTPUT_PATH)
    logger.info("Wrote combined file to %s (%d rows)", config.OUTPUT_PATH, len(df))


# ---------------------------------------------------------------------------
# Overlap protection
# ---------------------------------------------------------------------------
def acquire_lock() -> bool:
    """Returns True if we got the lock and should proceed, False if another
    run appears to already be in progress."""
    if config.LOCK_FILE.exists():
        age_minutes = (time.time() - config.LOCK_FILE.stat().st_mtime) / 60
        if age_minutes < config.LOCK_MAX_AGE_MINUTES:
            return False  # another run is very likely still active
        logger.warning(
            "Found a lock file %.0f minutes old -- treating it as left over "
            "from a crashed run rather than an active one. Proceeding.", age_minutes,
        )
    config.LOCK_FILE.parent.mkdir(parents=True, exist_ok=True)
    config.LOCK_FILE.write_text(str(time.time()))
    # atexit runs this on normal completion, any sys.exit(), an unhandled
    # error, or Ctrl+C -- covering every exit path in run() below without
    # needing a release_lock() call at each one individually. Only a true
    # forced kill (Task Manager "End Task", a power loss) would skip this --
    # that's what the staleness check above is the backup for.
    atexit.register(release_lock)
    return True


def release_lock():
    try:
        config.LOCK_FILE.unlink(missing_ok=True)
    except Exception:
        logger.error("Could not remove lock file:\n%s", traceback.format_exc())


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------
def run():
    setup_logging()
    logger.info("=== TrackStreet sync starting ===")

    if not acquire_lock():
        msg = (
            "Another run appears to already be in progress (a recent lock "
            "file exists) -- skipping this run rather than risk two "
            "instances colliding over the same files."
        )
        logger.warning(msg)
        send_alert("Skipped -- run already in progress", msg)
        sys.exit(3)  # distinct from 0/1/2 -- skipped, not a real failure

    if not config.TRACKSTREET_EMAIL or not config.TRACKSTREET_PASSWORD:
        msg = "TRACKSTREET_EMAIL / TRACKSTREET_PASSWORD missing from .env"
        logger.error(msg)
        send_alert("Config error", msg)
        sys.exit(1)

    paths_by_brand = {}
    failed_brands = []

    with sync_playwright() as p:

        def start_session():
            """Launch a browser, log in, and land on the report page.
            Called once normally, and again after each browser crash."""
            launch_kwargs = {"headless": config.HEADLESS}
            # Empty BROWSER_CHANNEL means Playwright's own bundled Chromium.
            # Both it and the machine's Edge crash on download at similar
            # rates, so this is not a reliability lever -- it's just no
            # longer hardcoded over the top of the config setting.
            if config.BROWSER_CHANNEL:
                launch_kwargs["channel"] = config.BROWSER_CHANNEL

            # A persistent profile, not a fresh throwaway browser -- so
            # TrackStreet's device-verification email only needs to be
            # handled once every ~30 days by a human, not on every run.
            config.PROFILE_DIR.mkdir(parents=True, exist_ok=True)
            ctx = p.chromium.launch_persistent_context(
                str(config.PROFILE_DIR), **launch_kwargs
            )
            pg = ctx.pages[0] if ctx.pages else ctx.new_page()
            pg.set_default_timeout(config.NAV_TIMEOUT_MS)
            with_retries(login, pg, what="Login")
            with_retries(navigate_to_reports, pg, what="Navigate to reports")
            return ctx, pg

        def close_quietly(ctx):
            try:
                ctx.close()
            except Exception:
                pass  # already dead -- that's the usual case here

        try:
            context, page = start_session()
        except Exception as exc:
            logger.error("Login/navigation failed after retries: %s", exc)
            send_alert(
                "Login failed -- run aborted",
                f"{exc}\n\nIf this mentions the verification page, the script "
                f"tried to read the code from Gmail and couldn't get through "
                f"-- the log below says why (bad app password, no email "
                f"arrived, code rejected). Fallback: run debug_explore.py "
                f"once, headed, and complete verification manually -- see "
                f"README.\n\nRecent log:\n{tail_log()}",
            )
            sys.exit(1)

        # The browser itself crashes intermittently while downloading an
        # export -- process exit 0xC0000005 / 0x80000003, surfacing here as
        # "Target page, context or browser has been closed". It happens on
        # both bundled Chromium and Edge, on a local profile, on the first
        # or second click, so the script can't prevent it. What it CAN do is
        # not lose the whole run to it: relaunch and retry the brand that
        # was in flight. Already-downloaded brands are on disk and are kept.
        #
        # Brands are worked through a queue rather than a for-loop so a
        # crashed brand can be retried without skipping it.
        remaining = list(config.BRANDS)
        attempts = {brand: 0 for brand in config.BRANDS}
        relaunches = 0

        while remaining:
            brand_name = remaining[0]
            try:
                paths_by_brand[brand_name] = export_brand(page, brand_name)
                remaining.pop(0)
                continue
            except Exception as exc:
                logger.error("Export failed for %s: %s", brand_name, exc)

            if page.is_closed():
                # Browser crash: the export may well have been fine. Give
                # this brand a fresh browser rather than counting it failed.
                if relaunches >= config.MAX_BROWSER_RELAUNCHES:
                    logger.error(
                        "Browser crashed again and the relaunch budget (%d) is "
                        "spent -- giving up on remaining brands: %s",
                        config.MAX_BROWSER_RELAUNCHES, ", ".join(remaining),
                    )
                    failed_brands.extend(remaining)
                    remaining.clear()
                    break
                relaunches += 1
                logger.warning(
                    "Browser crashed during %s -- relaunching (%d of %d) and "
                    "retrying that brand. %d export(s) already safe on disk.",
                    brand_name, relaunches, config.MAX_BROWSER_RELAUNCHES,
                    len(paths_by_brand),
                )
                close_quietly(context)
                try:
                    context, page = start_session()
                except Exception as exc:
                    logger.error("Could not restart the browser: %s", exc)
                    failed_brands.extend(remaining)
                    remaining.clear()
                    break
                continue  # same brand, fresh browser

            # Browser is alive, so this is a genuine export failure (bad
            # selector, stuck modal, TrackStreet error). Retry in place.
            screenshot_on_failure(page, f"export_failure_{brand_name}")
            attempts[brand_name] += 1
            if attempts[brand_name] > config.MAX_RETRIES:
                failed_brands.append(brand_name)
                remaining.pop(0)
            else:
                time.sleep(config.RETRY_DELAY_SEC)

        close_quietly(context)

    if not paths_by_brand:
        msg = "All brand exports failed -- nothing to combine."
        logger.error(msg)
        send_alert("All exports failed", f"{msg}\n\nRecent log:\n{tail_log()}")
        sys.exit(1)

    try:
        combined = combine_exports(paths_by_brand)
        combined = clean_dataframe(combined)
        write_output_atomically(combined)
    except Exception as exc:
        logger.error("Combine/write step failed: %s\n%s", exc, traceback.format_exc())
        send_alert("Combine/write failed", f"{exc}\n\nRecent log:\n{tail_log()}")
        sys.exit(1)

    # Publish even after a partial success: the CSV on disk already has
    # those brands missing, and Tableau should match it.
    publish_failed = False
    try:
        tableau_publish.publish(config.OUTPUT_PATH)
    except tableau_publish.PublishError as exc:
        publish_failed = True  # the reason is already logged
        send_alert(
            exc.alert_subject,
            f"{exc}\n\nThe CSV itself was written fine ({config.OUTPUT_PATH}) -- only the "
            f"Tableau Cloud upload failed, so Tableau still shows the last successful "
            f"publish.\n\nRecent log:\n{tail_log()}",
        )

    if failed_brands:
        msg = (
            f"Sync completed but {len(failed_brands)} brand(s) failed and were "
            f"excluded from the combined file: {', '.join(failed_brands)}."
        )
        logger.warning(msg)
        send_alert("Partial success -- some brands missing", f"{msg}\n\nRecent log:\n{tail_log()}")
        # 4 outranks 2: stale data in Tableau is the bigger problem.
        sys.exit(4 if publish_failed else 2)  # distinct from 0 (full success) and 1 (hard failure) in Task Scheduler's history
    elif publish_failed:
        sys.exit(4)
    else:
        logger.info("=== TrackStreet sync completed successfully ===")


if __name__ == "__main__":
    run()