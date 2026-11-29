import logging

from odoo import SUPERUSER_ID, api

_logger = logging.getLogger(__name__)

_FIELDS = ("approved_co_total", "revised_contract", "percent_complete",
           "previous_completed", "this_period", "holdback_to_date",
           "this_period_holdback", "earned_less_holdback", "previous_payments",
           "current_due")


def migrate(cr, version):
    """19.0.0.12.0 fixes how a claim finds the previous claim (latest earlier
    approved/invoiced claim, not the sum of all others). Recompute the stored
    progress figures of OPEN claims (draft / submitted / approved) so they use
    the fixed rule. Invoiced and cancelled claims keep the figures their
    invoice was raised from. Every change is logged; nothing is deleted and
    no state changes."""
    env = api.Environment(cr, SUPERUSER_ID, {})
    PA = env["cs.payment.application"].sudo()
    open_pas = PA.with_context(active_test=False).search(
        [("state", "in", ("draft", "submitted", "approved"))])
    if not open_pas:
        return
    before = {pa.id: {f: pa[f] for f in _FIELDS} for pa in open_pas}
    for fname in _FIELDS:
        env.add_to_compute(PA._fields[fname], open_pas)
    open_pas.flush_recordset()
    open_pas.invalidate_recordset(list(_FIELDS))
    for pa in open_pas:
        changed = {f: (before[pa.id][f], pa[f]) for f in _FIELDS
                   if round(before[pa.id][f] or 0.0, 2) != round(pa[f] or 0.0, 2)}
        if changed:
            _logger.warning("cs_commercial 19.0.0.12.0: %s recomputed: %s",
                            pa.name, changed)
        else:
            _logger.info("cs_commercial 19.0.0.12.0: %s unchanged", pa.name)
