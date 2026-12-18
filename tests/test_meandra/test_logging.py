"""Tests of the structured formatter: the context and the details of an error are added once, as text."""

import logging
from io import StringIO
from pathlib import Path
from typing import Iterator

import pytest

from meandra.core.errors import MeandraError
from meandra.logging import configure_logging, get_logger
from meandra.logging.config import StructuredFormatter
from meandra.logging.context import LogContextManager


def make_record(msg: str, *args: object, exc: Exception | None = None) -> logging.LogRecord:
    """Create a record with arguments that the formatter has to interpolate."""
    exc_info = (type(exc), exc, None) if exc is not None else None
    return logging.LogRecord("meandra.test", logging.INFO, __file__, 1, msg, args, exc_info)


@pytest.fixture(name="restored_logger")
def fixture_restored_logger() -> Iterator[None]:
    """Restore the state of the logger of the package after its configuration."""
    logger = logging.getLogger("meandra")
    state = (logger.level, logger.handlers[:], logger.propagate)
    yield
    for handler in logger.handlers:
        handler.close()
    logger.setLevel(state[0])
    logger.handlers[:] = state[1]
    logger.propagate = state[2]


def test_context_with_a_percent_sign_keeps_a_lazy_message() -> None:
    """The context is plain text: its percent signs are not conversion specifiers."""
    formatter = StructuredFormatter(fmt="%(message)s")
    with LogContextManager(workflow_name="split 80%", run_id="50%d", node_name="%s"):
        text = formatter.format(make_record("loaded %d rows", 3))
    assert text == "[node=%s] [wf=split 80%] [run=50%d] loaded 3 rows"


def test_error_details_with_a_percent_sign_keep_a_lazy_message() -> None:
    """The details of an error are plain text as well."""
    formatter = StructuredFormatter(fmt="%(message)s", include_context=False)
    text = formatter.format(make_record("node %s failed", "fit", exc=MeandraError("at 80% load")))
    assert text.startswith("node fit failed | error=")
    assert "at 80% load" in text


def test_message_without_arguments_keeps_its_percent_signs() -> None:
    """A message without arguments is not interpolated."""
    formatter = StructuredFormatter(fmt="%(message)s")
    with LogContextManager(run_id="r1"):
        assert formatter.format(make_record("at 80%")) == "[run=r1] at 80%"


def test_each_handler_receives_the_context_once(tmp_path: Path, restored_logger: None) -> None:
    """The console and the file share the record, so the formatter must not change it."""
    stream = StringIO()
    log_file = tmp_path / "run.log"
    configure_logging(stream=stream, log_file=str(log_file), format_string="%(message)s")
    with LogContextManager(run_id="r1"):
        get_logger("test").info("loaded %d rows", 3)
    assert stream.getvalue() == "[run=r1] loaded 3 rows\n"
    assert log_file.read_text() == "[run=r1] loaded 3 rows\n"
