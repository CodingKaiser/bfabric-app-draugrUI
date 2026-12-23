"""
Command builders for Draugr and BF registration.

Neither builder runs the commands it builds: build_draugr_args() runs nothing,
and generate_registration_command() only runs ssh ls checks (check_if_file_exists())
and returns its two commands for the caller to run.

  build_draugr_args()        — builds draugr's own arguments for a run. They are
                                queued with draugr-queue on the run's server (see
                                utils/draugr_queue.py), which quotes them once
                                for the ssh hop.

  generate_registration_command()   — locates the run's dataset file on fgcz-h-082,
                                then returns two commands: one to grep the selected
                                order IDs into a registration bash script, and one to
                                execute that script via nohup.

  check_if_file_exists()     — helper that runs an SSH ls via subprocess and
                                returns True/False; used internally by
                                generate_registration_command() to find the dataset file.
"""

import subprocess


def _format_flag_value(value):
    """
    Strip one layer of quotes a user wrapped around a custom flag value.

    Users often wrap their input in quotes (the documentation shows quoted
    examples), which would otherwise end up as literal quote characters inside
    the argument value. No shell quoting happens here: the value travels as one
    argv element, and utils/draugr_queue.py quotes it for the server's shell.
    """
    stripped = value.strip()
    if len(stripped) >= 2 and stripped[0] == stripped[-1] and stripped[0] in ('"', "'"):
        stripped = stripped[1:-1].strip()
    return stripped


# Fixed paths build_draugr_args passes on every run; the UI shows them muted.
FIXED_ARGS = {
    "--login-config": "/home/illumina/bfabric_cred/.bfabricpy.yml",
    "--analysis-folder": "/export/local/analyses",
    "--scripts-destination": "/srv/GT/analysis/datasets",
}


def build_draugr_args(
    order_list,
    skip_gstore=False,
    skip_postprocessing=False,
    skip_demux=False,
    disable_wizard=False,
    skip_raw_qc=False,
    bases2fastq_flags=None,
    bclconvert_flags=None,
    bases_mask=None,
    barcode_mismatches=None,
    raw_orders=None,
    demux_orders=None,
):
    """
    Build draugr's arguments for reprocessing orders of a run.

    The run folder is not among them: draugr-queue takes it as its own
    --run-folder and refuses it among draugr's arguments.

    Args:
        order_list (list): List of order IDs to process.
        skip_gstore (bool): Skip the Gstore copy step.
        skip_postprocessing (bool): Skip post-demultiplexing processing.
        skip_demux (bool): Skip demultiplexing step.
        disable_wizard (bool): Disable the wizard.
        skip_raw_qc (bool): Skip generation of RawQC report.
        bases2fastq_flags (str): Custom Bases2fastq flags.
        bclconvert_flags (str): Custom bclconvert flags.
        bases_mask (str): Illumina-only bases mask override (--bases-mask).
        barcode_mismatches (str): Illumina-only barcode mismatch override, "0"/"1"/"2".
        raw_orders (list): Orders to deliver as raw (BCL) data, whatever B-Fabric says.
        demux_orders (list): Orders to demultiplex, whatever B-Fabric says.

    Returns:
        list[str]: draugr's argv, one element per argument.

    Raises:
        ValueError: if an order is in both raw_orders and demux_orders, which
        draugr refuses too, or in either but not in order_list: draugr reprocesses
        only order_list, so an override of any other order would have no effect.
    """
    raw = {str(o) for o in raw_orders or []}
    demux = {str(o) for o in demux_orders or []}
    both = raw & demux
    if both:
        raise ValueError(
            f"Order(s) {', '.join(sorted(both))} cannot be both delivered raw and demultiplexed."
        )
    unselected = (raw | demux) - {str(o) for o in order_list}
    if unselected:
        raise ValueError(
            f"Order(s) {', '.join(sorted(unselected))} are overridden but not selected for DMX."
        )

    args = [arg for pair in FIXED_ARGS.items() for arg in pair]

    if skip_gstore:
        args.append("--skip-gstore-copy")
    if skip_postprocessing:
        args.append("--skip-post-demux")
    if skip_demux:
        args.append("--skip-demux")
    if disable_wizard:
        args.append("--disable-wizard")
    if skip_raw_qc:
        args.append("-xq")
    # --flag=value, because a custom flags string starts with '-' and argparse
    # would otherwise read it as the next flag rather than as this flag's value.
    if bases2fastq_flags:
        args.append(
            "--custom-bases2fastq-flags=" + _format_flag_value(bases2fastq_flags)
        )
    if bclconvert_flags:
        args.append("--custom-bclconvert-flags=" + _format_flag_value(bclconvert_flags))
    # --bases-mask and --barcode-mismatches are separate top-level flags as of
    # draugr v2.8.0. Same --flag=value form: the mask can legitimately start with '-'.
    if bases_mask:
        args.append("--bases-mask=" + _format_flag_value(bases_mask))
    if barcode_mismatches:
        args.append("--barcode-mismatches=" + _format_flag_value(barcode_mismatches))
    # Override B-Fabric's requestBclFile / demultiplexingrequired, as of draugr v3.1.1.
    if raw_orders:
        args += ["--raw-orders", ",".join(str(elt) for elt in raw_orders)]
    if demux_orders:
        args += ["--demux-orders", ",".join(str(elt) for elt in demux_orders)]

    args += ["--reprocess-orders", ",".join(str(elt) for elt in order_list)]
    return args


def check_if_file_exists(ssh_command):
    try:
        subprocess.check_output(ssh_command, shell=True)
        return True
    except subprocess.CalledProcessError:
        return False


def registration_order_pattern(order_list):
    """
    Extended regex matching the script lines of exactly these orders.

    Each order's lines name its datasets o<order>_..., so anchoring on that prefix
    keeps order 123 from also picking up the lines of order 1234.
    """
    orders = [str(elt) for elt in order_list]
    if not orders or not all(o.isdigit() for o in orders):
        raise ValueError(f"Order ids must be numeric: {order_list!r}")
    return f"o({'|'.join(orders)})_"


def generate_registration_command(
    order_list, run_name, submission, allow_duplicate_name=False
):
    """
    Generate the commands that register the orders' datasets in B-Fabric.

    Args:
        order_list (list): List of numeric order IDs to process.
        run_name (str): Run name.
        submission (str): registration_status.submission_id(), which names the
            generated script and its log.
        allow_duplicate_name (bool): Register even if B-Fabric already has a
            workunit with the dataset's name, as for a redelivery.

    Returns:
        tuple: (generate, execute) command strings for BF registration, or
        (False, False) if the run has no <RUN>_sushification.sh.

    Raises:
        ValueError: if an order id is not numeric.
    """

    ssh_login = "trxcopy@fgcz-h-082"
    remote_path = "/srv/GT/analysis/datasets"
    script_name = f"{run_name}_sushification.sh"
    order_pattern = registration_order_pattern(order_list)

    check_file_command_original = f"ssh {ssh_login} 'ls {remote_path}/{script_name}'"
    check_file_command_processed = (
        f"ssh {ssh_login} 'ls {remote_path}/processed/{script_name}'"
    )
    check_file_command_iseq = f"ssh {ssh_login} 'ls {remote_path}/ISeq/{script_name}'"

    in_orig = check_if_file_exists(check_file_command_original)
    in_proc = check_if_file_exists(check_file_command_processed)
    in_iseq = check_if_file_exists(check_file_command_iseq)

    if not in_orig and not in_proc and not in_iseq:
        return False, False

    if in_orig:
        script = f"{remote_path}/{script_name}"
    elif in_iseq:
        script = f"{remote_path}/ISeq/{script_name}"
    else:
        script = f"{remote_path}/processed/{script_name}"

    # draugr discards the errors of the dataset registration; keep them for the log.
    edits = "s# 2> /dev/null##"
    if allow_duplicate_name:
        edits += "; s#--input_dataset_application #--allow_duplicate_name &#"
    orders_script = f"{remote_path}/draugrUI/{submission}_orders.sh"
    generate_bash_script = f'''ssh {ssh_login} "grep -E '{order_pattern}' {script} | uniq -u | sed '{edits}' > {orders_script}"'''

    execute_bash_script = f'''ssh {ssh_login} "nohup bash -lc 'cd /srv/sushi/production/master && bash {orders_script} &> {remote_path}/draugrUI/{submission}.log &' &> output.log"'''

    # if in_orig:
    #     ssh_command = f'''ssh trxcopy@fgcz-h-031 "nohup bash -lc 'cd /srv/sushi/production/master && grep '{order_string}' /srv/GT/analysis/datasets/{run_name}* | uniq -u | bash -s &> /srv/GT/analysis/datasets/draugrUI/output.log &' &> output.log"'''
    # else:
    #     ssh_command = f'''ssh trxcopy@fgcz-h-031 "nohup bash -lc 'cd /srv/sushi/production/master && grep '{order_string}' /srv/GT/analysis/datasets/processed/{run_name}* | uniq -u | bash -s &> /srv/GT/analysis/datasets/draugrUI/output.log &' &> output.log"'''

    return generate_bash_script, execute_bash_script
