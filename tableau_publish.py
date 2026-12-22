"""
Publish the combined TrackStreet CSV to Tableau Cloud as a .hyper extract.

Called at the end of every hourly run (see run() in trackstreet_sync.py),
right after the CSV is written. Can also be run on its own to publish the
CSV that's already on disk, without re-scraping TrackStreet:

    python tableau_publish.py

What it does:
    1. Builds a .hyper file from the CSV with the Tableau Hyper API, in a
       temp folder outside OneDrive
    2. Signs in to Tableau Cloud with a Personal Access Token
    3. Publishes it to TABLEAU_PROJECT as TABLEAU_DATASOURCE_NAME, mode
       Overwrite (creates the data source the first time)
    4. Deletes the temp .hyper file, whether or not the publish worked

The connection and token come from Windows *user* environment variables
(see README "Publishing to Tableau Cloud"), never from code:
    TABLEAU_SERVER_URL, TABLEAU_SITE, TABLEAU_PAT_NAME, TABLEAU_PAT_SECRET

Every attempt ends with one "RESULT:" line in logs/tableau_publish.log
(timestamp, SUCCESS/FAILURE, row count, error).

Exit codes when run on its own: 0 = published, 1 = failed.
"""

import csv
import logging
import logging.handlers
import shutil
import sys
import tempfile
import time
import traceback
from pathlib import Path
from urllib.parse import urlparse

import requests
import tableauserverclient as TSC
import truststore
from tableauhyperapi import (
    NULLABLE,
    Connection,
    CreateMode,
    HyperException,
    HyperProcess,
    SqlType,
    TableDefinition,
    TableName,
    Telemetry,
    escape_string_literal,
)
from tableauserverclient.server.endpoint.exceptions import InternalServerError

import config

# A child of trackstreet_sync's logger, so during the hourly run these lines
# also land in trackstreet_sync.log -- and so in alert emails' "Recent log".
logger = logging.getLogger("trackstreet_sync.tableau")

# The schema/table name Tableau's own extracts use. Sticking to it keeps the
# published data source looking like any other extract to Tableau.
TABLE = TableName("Extract", "Extract")

# Columns that clean_dataframe() in trackstreet_sync.py converts away from
# text, so Tableau gets real numbers/dates/booleans and existing SUMs, date
# filters, etc. keep working. Everything else is published as text --
# including UPC and SKU, which look numeric but carry leading zeros (over
# half of all UPCs start with 0), and any column TrackStreet adds later,
# since text always loads. If a conversion in clean_dataframe() changes,
# change it here too.
COLUMN_TYPES = {
    "MAP": SqlType.double(),
    "Offer Price": SqlType.double(),
    "Date/Time": SqlType.timestamp(),  # UTC, as TrackStreet reports it
    "Buy Box Winner": SqlType.bool(),
    "Has Amazon Discount": SqlType.bool(),
    "Out of Stock": SqlType.bool(),
    "Price In Cart": SqlType.bool(),
}

REQUIRED_SETTINGS = ("TABLEAU_SERVER_URL", "TABLEAU_SITE", "TABLEAU_PAT_NAME", "TABLEAU_PAT_SECRET")

# Per-request network timeout. The extract is a couple of MB, so a healthy
# upload takes seconds; this only stops a dead connection hanging the run.
HTTP_TIMEOUT_SEC = 300


class PublishError(Exception):
    """A publish failure, with a message written for a person -- it goes
    into the log, the console and the alert email as-is."""

    def __init__(self, message: str, alert_subject: str = "Tableau publish failed"):
        super().__init__(message)
        self.alert_subject = alert_subject


# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
def setup_logging(console: bool = False):
    """console=True is for running this file on its own, where nothing else
    is printing to the screen. During the hourly run, trackstreet_sync's
    logger already prints these lines."""
    if logger.handlers:
        return  # already configured
    config.LOG_DIR.mkdir(parents=True, exist_ok=True)
    logger.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", "%Y-%m-%d %H:%M:%S")

    file_handler = logging.handlers.RotatingFileHandler(
        config.LOG_DIR / "tableau_publish.log", maxBytes=1_000_000, backupCount=3, encoding="utf-8"
    )
    file_handler.setFormatter(fmt)
    logger.addHandler(file_handler)

    if console:
        console_handler = logging.StreamHandler(sys.stdout)
        console_handler.setFormatter(fmt)
        logger.addHandler(console_handler)


# ---------------------------------------------------------------------------
# Step 1: CSV -> .hyper
# ---------------------------------------------------------------------------
def build_hyper(csv_path: Path, hyper_path: Path) -> int:
    """Load the CSV into a new .hyper file and return its row count.

    Column names and order come straight from the CSV header, unchanged, so
    they match the field names dashboards already use."""
    with open(csv_path, encoding="utf-8-sig", newline="") as f:
        header = next(csv.reader(f), None)
    if not header:
        raise PublishError(f"The CSV is empty (not even a header row): {csv_path}\nNothing was published.")

    table = TableDefinition(
        TABLE,
        [TableDefinition.Column(name, COLUMN_TYPES.get(name, SqlType.text()), NULLABLE) for name in header],
    )

    # log_dir: Hyper writes its own hyperd.log, by default into whatever
    # folder you ran from -- i.e. this project. Keep it next to the temp
    # .hyper file instead so it's cleaned up along with it.
    with HyperProcess(
        Telemetry.DO_NOT_SEND_USAGE_DATA_TO_TABLEAU, parameters={"log_dir": str(hyper_path.parent)}
    ) as hyper:
        with Connection(hyper.endpoint, hyper_path, CreateMode.CREATE_AND_REPLACE) as conn:
            conn.catalog.create_schema(TABLE.schema_name)
            conn.catalog.create_table(table)
            # Hyper reads the file itself (COPY), much faster than inserting
            # row by row. NULL '': pandas writes missing values as empty
            # fields; load those as real NULLs, like Tableau's CSV connector.
            return conn.execute_command(
                f"COPY {TABLE} FROM {escape_string_literal(str(csv_path))} "
                "WITH (FORMAT csv, HEADER true, NULL '', ENCODING 'utf-8')"
            )


# ---------------------------------------------------------------------------
# Step 2: publish to Tableau Cloud
# ---------------------------------------------------------------------------
def _server_url(raw: str) -> str:
    """Keep only the https://host part TSC wants, so pasting the full
    browser address (https://xx.online.tableau.com/#/site/abc/home) works."""
    parsed = urlparse(raw if "://" in raw else "https://" + raw)
    return f"{parsed.scheme}://{parsed.netloc}"


def _project_path(project: TSC.ProjectItem, by_id: dict) -> list[str]:
    """Names from the top-level project down to this one."""
    names = []
    while project:
        names.append(project.name)
        project = by_id.get(project.parent_id)
    return names[::-1]


def _find_project_id(server: TSC.Server) -> str:
    if config.TABLEAU_PROJECT_ID:
        return config.TABLEAU_PROJECT_ID

    # TABLEAU_PROJECT is a name or a path through nested projects, e.g.
    # "Zurn/Business Unit/Brass/Development". A project matches if its full
    # path ends with that, so a bare "Development" matches every project of
    # that name, and adding parents narrows it down.
    wanted = [part.strip() for part in config.TABLEAU_PROJECT.split("/") if part.strip()]
    projects = list(TSC.Pager(server.projects))
    by_id = {p.id: p for p in projects}
    paths = {p.id: _project_path(p, by_id) for p in projects}
    matches = [p for p in projects if paths[p.id][-len(wanted):] == wanted]
    if not matches:
        raise PublishError(
            f"No project '{config.TABLEAU_PROJECT}' on site '{config.TABLEAU_SITE}' "
            f"-- or your account can't see it. Check the spelling (TABLEAU_PROJECT in .env) "
            f"and that you have access to it in the Tableau Cloud web page."
        )
    if len(matches) > 1:
        # Nested projects can share a name (e.g. a "Development" folder under
        # each business unit). Guessing could publish to the wrong one.
        listing = "\n".join(f"    {'/'.join(paths[p.id])}  (id={p.id})" for p in matches)
        raise PublishError(
            f"{len(matches)} projects match '{config.TABLEAU_PROJECT}', so it's unclear which "
            f"to publish to:\n{listing}\nPut the full path in .env as TABLEAU_PROJECT "
            f"(e.g. Zurn/Business Unit/Brass/Development), or the id as TABLEAU_PROJECT_ID."
        )
    return matches[0].id


def publish_hyper(hyper_path: Path) -> TSC.DatasourceItem:
    # The company network inspects HTTPS and re-signs it with an internal
    # certificate that Windows trusts but requests' own certificate list
    # doesn't -- every call failed with CERTIFICATE_VERIFY_FAILED until this.
    # truststore makes Python check certificates against the Windows store
    # instead, so verification stays on (never use verify=False here: that
    # would hand the token to anyone in the middle). Applies process-wide.
    truststore.inject_into_ssl()

    auth = TSC.PersonalAccessTokenAuth(
        config.TABLEAU_PAT_NAME, config.TABLEAU_PAT_SECRET, site_id=config.TABLEAU_SITE
    )
    server = TSC.Server(_server_url(config.TABLEAU_SERVER_URL), http_options={"timeout": HTTP_TIMEOUT_SEC})
    # Before signing in, not after: TSC otherwise signs in on its oldest
    # default API version (2.4), and token sign-in arrived in 3.6. Never
    # raises -- if the server can't be reached it keeps the default, and the
    # sign-in below then reports the real network error.
    server.use_server_version()
    # The with-block signs out again afterwards, even if publishing fails.
    with server.auth.sign_in(auth):
        logger.info("Signed in to Tableau Cloud (site '%s').", config.TABLEAU_SITE)
        item = TSC.DatasourceItem(_find_project_id(server), name=config.TABLEAU_DATASOURCE_NAME)
        return server.datasources.publish(item, str(hyper_path), TSC.Server.PublishMode.Overwrite)


# ---------------------------------------------------------------------------
# Turning failures into messages a person can act on
# ---------------------------------------------------------------------------
def _explain(exc: Exception) -> PublishError:
    """Wrap any failure as a PublishError whose message says what went wrong
    and what to do about it. Order matters: SSLError is a kind of
    ConnectionError, so it's checked first."""
    if isinstance(exc, PublishError):
        return exc

    if isinstance(exc, TSC.FailedSignInError):
        return PublishError(
            "!!! TABLEAU SIGN-IN FAILED -- THE PERSONAL ACCESS TOKEN HAS MOST LIKELY EXPIRED !!!\n"
            "Tableau Cloud rejected the token. Usual cause: it expired (tokens have a maximum\n"
            "lifetime, and also expire after going unused for a while) or was revoked.\n"
            "To fix:\n"
            "  1. Tableau Cloud > your profile picture > My Account Settings > Personal Access\n"
            "     Tokens: create a new token (you can delete the old one).\n"
            "  2. Store it: setx TABLEAU_PAT_NAME \"<name>\"  and  setx TABLEAU_PAT_SECRET \"<secret>\"\n"
            "  3. Sign out of Windows and back in, then run: python tableau_publish.py\n"
            "Other possible causes: the secret was pasted wrong, or TABLEAU_SITE isn't the site\n"
            "name from your Tableau Cloud address (the part after /site/).\n"
            f"Tableau said: {exc.code} {exc.summary} -- {exc.detail}",
            alert_subject="ACTION NEEDED: Tableau token expired or invalid -- publish failed",
        )

    if isinstance(exc, TSC.ServerResponseError):
        details = f"Tableau said: {exc.code} {exc.summary} -- {exc.detail}"
        if str(exc.code).startswith("403"):
            return PublishError(
                f"PERMISSION DENIED publishing '{config.TABLEAU_DATASOURCE_NAME}' to project "
                f"'{config.TABLEAU_PROJECT}'. Your Tableau account needs a Creator/Explorer "
                f"(can publish) license and publish permission on that project -- and to "
                f"overwrite an existing data source, permission to overwrite it (normally its "
                f"owner or a project leader). Ask your Tableau site admin.\n{details}"
            )
        if str(exc.code).startswith("404"):
            return PublishError(f"Tableau couldn't find the site, project or data source.\n{details}")
        return PublishError(f"Tableau Cloud refused the request.\n{details}")

    if isinstance(exc, InternalServerError):
        return PublishError(
            f"Tableau Cloud had an internal error ({exc.code}). Usually temporary on their side "
            f"-- the next hourly run will try again. If it keeps happening, check "
            f"https://status.tableau.com"
        )

    if isinstance(exc, requests.exceptions.SSLError):
        return PublishError(
            "Couldn't make a secure connection to Tableau Cloud (certificate problem). On a "
            "company network this usually means HTTPS traffic is being inspected and Python "
            f"doesn't trust the company's certificate -- an IT question.\nDetails: {exc}"
        )

    if isinstance(exc, (requests.exceptions.ConnectionError, requests.exceptions.Timeout)):
        return PublishError(
            f"Couldn't reach Tableau Cloud at {config.TABLEAU_SERVER_URL} -- network problem "
            f"(offline, VPN, proxy, or a wrong TABLEAU_SERVER_URL). The next hourly run will "
            f"try again.\nDetails: {exc}"
        )

    if isinstance(exc, HyperException):
        return PublishError(f"Building the .hyper extract from the CSV failed: {exc}")

    return PublishError(f"Unexpected error: {type(exc).__name__}: {exc}")


# Everything _explain() has a specific message for. (SSLError and the other
# connection errors are all requests ConnectionErrors.)
ANTICIPATED_ERRORS = (
    PublishError,
    TSC.FailedSignInError,
    TSC.ServerResponseError,
    InternalServerError,
    requests.exceptions.ConnectionError,
    requests.exceptions.Timeout,
    HyperException,
)


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------
def publish(csv_path: Path, require_config: bool = False) -> int | None:
    """Build and publish csv_path. Returns the number of rows published.

    If none of the TABLEAU_* variables are set, returns None without doing
    anything -- unless require_config is True. That's how the hourly run
    treats it: the same "leave blank to disable" convention as email alerts.
    Anything else that goes wrong raises PublishError."""
    setup_logging()

    missing = [name for name in REQUIRED_SETTINGS if not getattr(config, name)]
    if len(missing) == len(REQUIRED_SETTINGS) and not require_config:
        logger.info("Tableau publish skipped -- the TABLEAU_* environment variables aren't set.")
        return None

    started = time.time()
    rows = None
    target = f"{config.TABLEAU_PROJECT} / {config.TABLEAU_DATASOURCE_NAME}"
    # Temp folder under %TEMP% (local disk) -- not OneDrive, whose sync can
    # lock files while they're being written.
    tmp_dir = Path(tempfile.mkdtemp(prefix="trackstreet_hyper_"))
    try:
        if missing:
            raise PublishError(
                "Tableau settings missing: " + ", ".join(missing) + ". Set them with setx (see README "
                "\"Publishing to Tableau Cloud\"), then sign out of Windows and back in -- or at least "
                "close and reopen VS Code / the terminal -- so this program can see them."
            )
        if not csv_path.is_file():
            raise PublishError(f"CSV not found: {csv_path}\nNothing was published.")

        hyper_path = tmp_dir / f"{config.TABLEAU_DATASOURCE_NAME}.hyper"
        logger.info("Building extract from %s", csv_path)
        rows = build_hyper(csv_path, hyper_path)
        if rows == 0:
            # Overwriting with an empty extract would blank every dashboard.
            raise PublishError(
                f"The CSV has a header but no data rows: {csv_path}\n"
                f"Refusing to publish -- it would replace the data in Tableau with nothing."
            )
        logger.info("Built extract: %d rows, %.1f MB", rows, hyper_path.stat().st_size / 1e6)

        logger.info("Publishing to %s on %s (Overwrite)...", target, _server_url(config.TABLEAU_SERVER_URL))
        item = publish_hyper(hyper_path)
        logger.info("Published data source '%s' (id %s).", item.name, item.id)
    except Exception as exc:
        error = _explain(exc)
        if not isinstance(exc, ANTICIPATED_ERRORS):
            # Something _explain() has no specific message for -- keep the
            # full trace so it can be diagnosed.
            logger.error("Traceback:\n%s", traceback.format_exc())
        logger.error("%s", error)
        logger.error(
            "RESULT: FAILURE | rows=%s | %s | %.1fs | %s",
            rows if rows is not None else "-", target, time.time() - started, str(error).splitlines()[0],
        )
        if error is exc:
            raise
        raise error from exc
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        if tmp_dir.exists():
            logger.warning("Couldn't delete the temp extract folder %s -- safe to delete by hand.", tmp_dir)

    logger.info("RESULT: SUCCESS | rows=%d | %s | %.1fs", rows, target, time.time() - started)
    return rows


if __name__ == "__main__":
    setup_logging(console=True)
    csv_arg = Path(sys.argv[1]) if len(sys.argv) > 1 else config.OUTPUT_PATH
    try:
        publish(csv_arg, require_config=True)
    except PublishError:
        sys.exit(1)  # the reason has already been logged above
