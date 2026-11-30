"""Limit process logs to operational metadata in employee API and worker processes."""

import logging


def activate():
    previous = logging.getLogRecordFactory()
    if getattr(previous, "policy_safe", False):
        return

    def safe(*args, **kwargs):
        record = previous(*args, **kwargs)
        if record.name != "policy.audit":
            cls = record.exc_info[0].__name__ if record.exc_info else record.levelname
            record.msg = "component=%s event=%s"
            record.args = (record.name, cls)
            record.exc_info = None
            record.exc_text = None
            record.stack_info = None
        return record

    safe.policy_safe = True
    logging.setLogRecordFactory(safe)
