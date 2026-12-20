##############################################################################
# Copyright (c) Lawrence Livermore National Security, LLC and other Merlin
# Project developers. See top-level LICENSE and COPYRIGHT files for dates and
# other details. No copyright assignment is required to contribute to Merlin.
##############################################################################
"""Tests for validating `merlin.resources.walltime_shutdown_buffer` (issue #581)."""

import pytest

from merlin.spec.specification import MerlinSpec


SPEC_TEMPLATE = """
description:
    name: walltime_buffer_test
    description: test spec
study:
    - name: step1
      description: a step
      run:
          cmd: echo hi
merlin:
    resources:
{buffer_line}
        workers:
            w1:
                steps: [all]
"""


def load(buffer_line: str) -> MerlinSpec:
    return MerlinSpec.load_spec_from_string(SPEC_TEMPLATE.format(buffer_line=buffer_line), needs_verification=True)


def test_absent_key_is_backward_compatible():
    """Specs without the key load unchanged and the key is not added as a default."""
    spec = load("")
    assert "walltime_shutdown_buffer" not in spec.merlin["resources"]


@pytest.mark.parametrize(
    "line, expected",
    [
        ("        walltime_shutdown_buffer: 600", 600),
        ("        walltime_shutdown_buffer: '00:10:00'", "00:10:00"),
        ("        walltime_shutdown_buffer: 10:00", 600),  # YAML 1.1 sexagesimal integer = 600 seconds
        ("        walltime_shutdown_buffer: '1-00:00:00'", "1-00:00:00"),
    ],
)
def test_valid_values(line, expected):
    """Positive seconds and [[D-]HH:]MM:SS strings are accepted."""
    assert load(line).merlin["resources"]["walltime_shutdown_buffer"] == expected


@pytest.mark.parametrize(
    "line",
    [
        "        walltime_shutdown_buffer: true",
        "        walltime_shutdown_buffer: false",
        "        walltime_shutdown_buffer: 0",
        "        walltime_shutdown_buffer: -60",
        "        walltime_shutdown_buffer: 1.5",
        "        walltime_shutdown_buffer: ''",
        "        walltime_shutdown_buffer: 'ten minutes'",
        "        walltime_shutdown_buffer: '00:00:00'",
        "        walltime_shutdown_buffer: '1:75:00'",
        "        walltime_shutdown_buffer: [600]",
    ],
)
def test_invalid_values_are_rejected(line):
    """Booleans, zero, negatives, floats, and malformed strings fail spec verification."""
    with pytest.raises(Exception, match="walltime_shutdown_buffer"):
        load(line)
