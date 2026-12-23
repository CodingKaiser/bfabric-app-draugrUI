import subprocess
from pathlib import Path

import pytest

from utils import draugr_utils
from utils.draugr_utils import build_draugr_args


def _value(args, flag):
    """The value of a --flag=value argument."""
    (match,) = [a for a in args if a.startswith(flag + "=")]
    return match[len(flag) + 1 :]


def test_defaults_only_reprocess_the_orders():
    args = build_draugr_args(order_list=[12345, 12399])
    # draugr-queue takes the run folder itself and refuses it among draugr's arguments.
    assert not any(a.startswith("--run-folder") for a in args)
    # draugr (>= 3.0.1) logs to the production log folder by default.
    assert not any(a.startswith("--logger-rep") for a in args)
    assert args[-2:] == ["--reprocess-orders", "12345,12399"]
    assert not any(a.startswith("--skip") or a == "-xq" for a in args)


def test_switches_map_to_draugr_flags():
    args = build_draugr_args(
        order_list=[1],
        skip_gstore=True,
        skip_postprocessing=True,
        skip_demux=True,
        disable_wizard=True,
        skip_raw_qc=True,
    )
    for flag in [
        "--skip-gstore-copy",
        "--skip-post-demux",
        "--skip-demux",
        "--disable-wizard",
        "-xq",
    ]:
        assert flag in args


def test_flag_values_are_one_argument_each_and_unquoted():
    # Each value is one argv element; draugr_queue quotes for the ssh hop.
    args = build_draugr_args(
        order_list=[1],
        bclconvert_flags='"--tiles s_1_2201+s_1_2202;--num-unknown-barcodes-reported 20"',
        bases2fastq_flags="'--force-index-orientation'",
        bases_mask="-y36n*,I8n*",
        barcode_mismatches="0",
    )
    assert _value(args, "--custom-bclconvert-flags") == (
        "--tiles s_1_2201+s_1_2202;--num-unknown-barcodes-reported 20"
    )
    # Without --flag=value, argparse reads a lone "--force-index-orientation" as a flag.
    assert _value(args, "--custom-bases2fastq-flags") == "--force-index-orientation"
    assert _value(args, "--bases-mask") == "-y36n*,I8n*"
    assert _value(args, "--barcode-mismatches") == "0"


def test_empty_inputs_add_nothing():
    args = build_draugr_args(
        order_list=[1], bclconvert_flags="", bases_mask="", barcode_mismatches=""
    )
    assert not any(
        a.startswith(("--custom", "--bases-mask", "--barcode-mismatches")) for a in args
    )


def test_registration_pattern_matches_only_whole_order_ids():
    import re

    from utils.draugr_utils import registration_order_pattern

    pattern = re.compile(registration_order_pattern([12345, "123"]))
    assert pattern.search(
        "--dataset_name o12345_NovaSeq_260101_B014 --mango_run_name o12345_B014"
    )
    assert pattern.search("--next_dataset_name o123_Fastqc")
    assert not pattern.search("--dataset_name o12399_NovaSeq_260101_B014")
    assert not pattern.search("--project 12345")


def test_registration_pattern_rejects_non_numeric_ids():
    from utils.draugr_utils import registration_order_pattern

    for bad in (["1' ; rm -rf ~ '"], ["12a"], []):
        with pytest.raises(ValueError):
            registration_order_pattern(bad)


def test_delivery_mode_overrides():
    args = build_draugr_args(
        order_list=[12345, 678, 9], raw_orders=[12345, 678], demux_orders=["9"]
    )
    assert args[args.index("--raw-orders") + 1] == "12345,678"
    assert args[args.index("--demux-orders") + 1] == "9"
    assert "--raw-orders" not in build_draugr_args(order_list=[1], raw_orders=[])


def test_an_order_cannot_be_both_raw_and_demultiplexed():
    with pytest.raises(ValueError, match="12345"):
        build_draugr_args(
            order_list=[12345], raw_orders=[12345], demux_orders=["12345"]
        )


def test_an_override_must_be_a_selected_order():
    with pytest.raises(ValueError, match="222"):
        build_draugr_args(order_list=[111], raw_orders=[222])


@pytest.mark.parametrize("allow_duplicate_name", [False, True])
def test_registration_script_keeps_errors(monkeypatch, tmp_path, allow_duplicate_name):
    """Runs the generated command, with a local shell in place of ssh."""
    monkeypatch.setattr(draugr_utils, "check_if_file_exists", lambda command: True)
    generate, execute = draugr_utils.generate_registration_command(
        [12399], "X570", "X570_20261020T100000", allow_duplicate_name
    )
    datasets = "/srv/GT/analysis/datasets"
    assert f"{datasets}/draugrUI/X570_20261020T100000_orders.sh &> " in execute
    assert f"&> {datasets}/draugrUI/X570_20261020T100000.log" in execute

    fixture = Path(__file__).parent / "fixtures" / "X570_sushification.sh"
    (tmp_path / "draugrUI").mkdir()
    (tmp_path / fixture.name).write_text(fixture.read_text())
    command = generate.replace("ssh trxcopy@fgcz-h-082", "bash -c").replace(
        datasets, str(tmp_path)
    )
    subprocess.run(command, shell=True, check=True)
    script = (tmp_path / "draugrUI" / "X570_20261020T100000_orders.sh").read_text()
    register = script.splitlines()[0]
    assert "/dev/null" not in script
    assert "o12345" not in script
    assert register.endswith(" | tr -d '\\n')")
    assert ("--allow_duplicate_name --input_dataset_application 390" in register) == (
        allow_duplicate_name
    )
