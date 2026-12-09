"""scripts/audit.py: which entries of the exceptions file reach `uv audit`."""

import datetime

import pytest

from scripts.audit import EXCEPTIONS, ignore_flags

TODAY = datetime.date(2027, 1, 10)


def entry(vuln: str = "GHSA-jjg7-2v4v-x38h", reason: str = '"unused path"', expires: str = "2027-02-01") -> str:
    return f"[[exception]]\nid = {vuln!r}\nreason = {reason}\nexpires = {expires}\n"


def test_an_exception_applies_through_its_expiry_date_and_not_after() -> None:
    text = entry() + entry("CVE-2024-3651", expires="2027-01-10") + entry("PYSEC-2024-60", expires="2027-01-09")
    assert ignore_flags(text, TODAY) == ["--ignore=GHSA-jjg7-2v4v-x38h", "--ignore=CVE-2024-3651"]


@pytest.mark.parametrize(
    "text",
    [
        "[[exception]]\nid = 'GHSA-jjg7-2v4v-x38h'\nreason = 'no expiry'\n",
        entry(reason='""'),
        entry(reason="' '"),
        entry(vuln="--frozen"),
        entry(vuln="GHSA--"),
        entry(vuln="GHSA-x --frozen"),
        entry(expires='"2027-02-01"'),
        entry(expires="2027-02-01T00:00:00Z"),
        entry(expires="2027-04-11"),
        entry() + "owner = 'someone'\n",
        "exception = 'GHSA-jjg7-2v4v-x38h'\n",
        "[ignore]\nids = ['GHSA-jjg7-2v4v-x38h']\n",
        "[[exception]\n",
    ],
)
def test_a_malformed_exception_fails_the_audit(text: str) -> None:
    with pytest.raises(ValueError):
        ignore_flags(text, TODAY)


def test_the_committed_exceptions_are_well_formed() -> None:
    ignore_flags(EXCEPTIONS.read_text(), datetime.datetime.now(datetime.UTC).date())
