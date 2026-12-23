"""
BF registration status of each order on a run.

An order moves through these states:

  Not demultiplexed  draugr has not written a block for it into the run's
                     <RUN>_sushification.sh yet
  Ready              the block exists, but no dataset is registered in B-Fabric
  Submitted          submitted from this app recently and still not registered.
                     Registration is asynchronous, and submitting again in the
                     meantime registers a duplicate dataset
  Failed             the last submission from this app was refused or failed, as
                     its log says, and no dataset was registered since
  Registered         B-Fabric holds a dataset for the order and the run. When
                     the script dates the order's delivery (draugr 3.1+), only
                     a dataset created since then counts: re-demultiplexing
                     delivers to a new gStore folder and leaves the earlier
                     delivery's dataset in B-Fabric

An order with a queued or running draugr job shows as being demultiplexed
instead, whatever its state before. A job without --reprocess-orders (a full
automatic run) counts for every order.

BF registration is checked against B-Fabric, not by where the script sits:
scripts are left in place after a successful run, and the script's trailing
`mv <RUN>* processed` runs even when a block failed.
"""

import json
import os
import re
from datetime import datetime, timedelta
from pathlib import Path

from utils import draugr_queue
from utils.bfabric_utils import get_logger, get_user_wrapper

DATASETS_DIR = Path("/srv/GT/analysis/datasets")
# Where draugr writes the script (ISeq for QC runs), and where it moves itself.
SCRIPT_DIRS = [DATASETS_DIR, DATASETS_DIR / "ISeq", DATASETS_DIR / "processed"]
SUBMITTED_WINDOW = timedelta(hours=1)
# draugr's delivery timestamp, one per execution, in local time like B-Fabric's dataset dates.
DELIVERY_FORMAT = "%Y-%m-%d--%H-%M-%S"
# Where the logs of the app's BF registrations are, <submission>.log.
LOG_DIR = DATASETS_DIR / "draugrUI"
# Where the app notes its BF registration submissions, for the Submitted status.
STATE_DIR = Path(os.environ.get("DRAUGRUI_STATE_DIR", "/srv/GT/analysis/draugrUI"))

NOT_DEMUXED = "Not demultiplexed"
READY = "Ready"
SUBMITTED = "Submitted"
FAILED = "Failed"
REGISTERED = "Registered"
DEMUXING = "Demultiplexing"


def find_registration_script(run_name, dirs=None):
    """Path of the run's <RUN>_sushification.sh, or None if draugr has not written one."""
    for folder in dirs or SCRIPT_DIRS:
        path = folder / f"{run_name}_sushification.sh"
        if path.is_file():
            return path
    return None


def demuxed_orders(script_text, run_name):
    """Order ids that have a dataset block for this run in the run's <RUN>_sushification.sh."""
    orders = set()
    for name in re.findall(r"--dataset_name (\S+)", script_text):
        match = re.fullmatch(rf"o(\d+)_.*_{re.escape(run_name)}", name)
        if match:
            orders.add(match.group(1))
    return orders


def delivery_times(script_text, run_name):
    """
    Order id -> when draugr started demultiplexing the order's current delivery.

    draugr 3.1+ ends each order's --run_alias with that execution's timestamp,
    as in o<order>_<RUN>_2026-11-27--10-15-42. Older scripts have
    --mango_run_name o<order>_<RUN> instead and give their orders no entry.
    """
    times = {}
    for alias in re.findall(r"--run_alias (\S+)", script_text):
        match = re.fullmatch(
            rf"o(\d+)_{re.escape(run_name)}_(\d{{4}}-\d\d-\d\d--\d\d-\d\d-\d\d)", alias
        )
        if match:
            times[match.group(1)] = datetime.strptime(match.group(2), DELIVERY_FORMAT)
    return times


def matching_dataset(datasets, order_id, run_name, delivered_at=None):
    """
    The newest B-Fabric dataset registered for this order and run, if any.

    Its name is the script's dataset name, o<order>_<instrument>_<date>_<RUN>,
    with the SUSHI dataset id appended, so match the pattern, not the exact name.
    Every delivery of the order gets that name. Given delivered_at, only a
    dataset created at or after it counts, since BF registration of a delivery
    comes after its demultiplexing.
    """
    pattern = re.compile(rf"o{order_id}_.*_{re.escape(run_name)}(_\d+)?")
    matches = [d for d in datasets if pattern.fullmatch(d.get("name", ""))]
    if delivered_at:
        matches = [
            d
            for d in matches
            if d.get("created") and datetime.fromisoformat(d["created"]) >= delivered_at
        ]
    # B-Fabric dates are "YYYY-MM-DD HH:MM:SS", so they sort as text.
    return max(matches, key=lambda d: d.get("created") or "", default=None)


def submission_id(run_name):
    """Name of a BF registration submitted now; its record, script and log are named after it."""
    return f"{run_name}_{datetime.now():%Y%m%dT%H%M%S}"


def record_submission(submission, run_name, orders, submitter, state_dir=None):
    """Note that orders were submitted for BF registration from the app, for the Submitted status."""
    folder = (state_dir or STATE_DIR) / "registered"
    folder.mkdir(parents=True, exist_ok=True)
    record = {
        "run": run_name,
        "orders": [str(o) for o in orders],
        "submitter": submitter,
        "submitted_at": datetime.now().isoformat(timespec="seconds"),
    }
    (folder / f"{submission}.json").write_text(json.dumps(record, indent=2))


def recent_submissions(run_name, now=None, state_dir=None):
    """Order id -> time it was last submitted for BF registration from the app, within SUBMITTED_WINDOW."""
    now = now or datetime.now()
    folder = (state_dir or STATE_DIR) / "registered"
    submitted = {}
    for path in sorted(folder.glob(f"{run_name}_*.json")):
        try:
            record = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        # The glob also matches runs whose name merely starts with this one.
        if record.get("run") != run_name:
            continue
        when = datetime.fromisoformat(record["submitted_at"])
        if now - when <= SUBMITTED_WINDOW:
            for order in record["orders"]:
                submitted[order] = record["submitted_at"]
    return submitted


def failed_registrations(run_name, state_dir=None, log_dir=None):
    """
    Order id -> why its last submission from the app failed, and when.

    sushi_fabric writes a BFABRIC_REGISTRATION_FAILED line with the dataset name
    and the reason to the submission's log. A later submission of the order
    clears its failure.
    """
    folder = (state_dir or STATE_DIR) / "registered"
    failures = {}
    for path in sorted(folder.glob(f"{run_name}_*.json")):
        try:
            record = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        # The glob also matches runs whose name merely starts with this one.
        if record.get("run") != run_name:
            continue
        for order in record["orders"]:
            failures.pop(order, None)
        log = (log_dir or LOG_DIR) / f"{path.stem}.log"
        try:
            text = log.read_text(errors="replace")
            failed_at = datetime.fromtimestamp(log.stat().st_mtime)
        except OSError:  # still starting, or submitted before the logs had this name
            continue
        for order, reason in re.findall(
            r"^BFABRIC_REGISTRATION_FAILED o(\d+)\S*: (.*)$", text, re.MULTILINE
        ):
            failures[order] = {
                "reason": reason,
                "failed_at": failed_at.isoformat(sep=" ", timespec="seconds"),
            }
    return failures


def _outdated(failure, dataset, delivered_at):
    """
    Whether an order's failure no longer matters: it concerns an earlier delivery,
    or this delivery is registered. Without delivered_at the dataset may be an
    earlier delivery's, so it only counts if it was created after the failure.
    """
    if delivered_at:
        return (
            bool(dataset) or datetime.fromisoformat(failure["failed_at"]) < delivered_at
        )
    return bool(dataset) and (dataset.get("created") or "") > failure["failed_at"]


def derive_statuses(
    orders,
    run_name,
    demuxed,
    datasets_by_order,
    submissions,
    demuxing,
    delivered=None,
    failures=None,
):
    """
    One status row per order. Pure, so it can be tested without B-Fabric or files.

    Args:
        orders: order ids on the run.
        demuxed: order ids with a block in the run's <RUN>_sushification.sh.
        datasets_by_order: order id -> B-Fabric datasets in that order's container.
        submissions: order id -> time it was last submitted for BF registration from the app.
        demuxing: order ids in a queued or running draugr job.
        delivered: order id -> when demultiplexing of its current delivery
            started, for orders the script dates (draugr 3.1+).
        failures: failed_registrations() of the run.
    """
    delivered = delivered or {}
    failures = failures or {}
    rows = []
    for order in (str(o) for o in orders):
        dataset = matching_dataset(
            datasets_by_order.get(order, []), order, run_name, delivered.get(order)
        )
        failure = failures.get(order)
        if failure and _outdated(failure, dataset, delivered.get(order)):
            failure = None
        if order in demuxing:
            status = DEMUXING
        elif failure:
            status = FAILED
        elif dataset:
            status = REGISTERED
        elif order in submissions:
            status = SUBMITTED
        elif order in demuxed:
            status = READY
        else:
            status = NOT_DEMUXED
        rows.append(
            {
                "order": order,
                "status": status,
                "dataset_id": dataset.get("id") if dataset else None,
                "dataset_name": dataset.get("name") if dataset else None,
                "submitted_at": submissions.get(order),
                "error": failure["reason"] if failure else None,
            }
        )
    return rows


def fetch_datasets(token_data, orders):
    """Order id -> datasets in that order's container, read with the user's permissions."""
    if not orders:
        return {}
    L = get_logger(token_data)
    datasets = L.logthis(
        api_call=get_user_wrapper(token_data).read,
        endpoint="dataset",
        obj={"containerid": [str(o) for o in orders]},
        max_results=None,
        flush_logs=True,
    )
    by_order = {}
    for dataset in datasets:
        container = str(dataset.get("container", {}).get("id", ""))
        by_order.setdefault(container, []).append(dataset)
    return by_order


def demuxing_orders(queue_state, run_folder, orders):
    """Order ids in a queued or running draugr job for the run; a full run covers them all."""
    demuxing = set()
    for job in draugr_queue.active_for_run(queue_state, run_folder):
        demuxing.update(str(o) for o in (job["orders"] or orders))
    return demuxing


def order_statuses(token_data, run_name, run_folder, orders, queue_state):
    """
    Status rows for every order on the run, from the script, B-Fabric, the app and the queue.

    run_name is the B-Fabric run name (X570), which names the script and the
    datasets; run_folder is the run's data folder, which names its draugr jobs.
    queue_state is the server's draugr_queue.status(), or None if it could not be read.
    """
    script = find_registration_script(run_name)
    script_text = script.read_text() if script else ""
    demuxed = demuxed_orders(script_text, run_name)
    demuxing = (
        demuxing_orders(queue_state, run_folder, orders) if queue_state else set()
    )
    return derive_statuses(
        orders,
        run_name,
        demuxed,
        fetch_datasets(token_data, orders),
        recent_submissions(run_name),
        demuxing,
        delivery_times(script_text, run_name),
        failed_registrations(run_name),
    )
