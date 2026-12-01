# License OPL-1. See the module manifest license key.
import json
import logging
import re
from datetime import timedelta

import psycopg2

from markupsafe import Markup, escape

from odoo import _, api, fields, models
from odoo.exceptions import AccessError, UserError

from odoo.addons.dt_edi_orderful.services.client import OrderfulClient, OrderfulUncertain

_LOCKED_STATES = ('sent', 'done', 'unknown', 'sending', 'rejected')
_SEND_LOCK_TIMEOUT = '5s'
_ORDERFUL_ID = re.compile(r'[A-Za-z0-9._:-]{1,64}$')

_logger = logging.getLogger(__name__)


class DtEdiMessage(models.Model):
    _name = 'dt.edi.message'
    _description = 'EDI message'
    _inherit = ['mail.thread', 'mail.activity.mixin']
    _order = 'id desc'

    name = fields.Char(required=True, copy=False, default=lambda self: _('New'), readonly=True)
    direction = fields.Selection(
        [('in', 'Inbound'), ('out', 'Outbound')],
        required=True,
        index=True,
        tracking=True,
    )
    document_type = fields.Selection(
        [
            ('850', '850 Purchase Order'),
            ('855', '855 PO Acknowledgement'),
            ('856', '856 Advance Ship Notice'),
            ('810', '810 Invoice'),
            ('997', '997 Functional Acknowledgement'),
            ('864', '864 Text Message'),
            ('other', 'Unsupported'),
        ],
        string="Document",
        required=True,
        index=True,
        tracking=True,
    )
    state = fields.Selection(
        [
            ('draft', 'Draft'),
            ('ready', 'Ready'),
            ('sent', 'Sent'),
            ('sending', 'Sending'),
            ('unknown', 'Unknown'),
            ('rejected', 'Rejected'),
            ('received', 'Received'),
            ('error', 'Error'),
            ('done', 'Done'),
        ],
        required=True,
        default='draft',
        index=True,
        tracking=True,
    )
    partner_id = fields.Many2one('res.partner', string="Customer", index=True, tracking=True)
    trading_partner_id = fields.Many2one('dt.edi.partner', string="Trading partner", index=True, tracking=True)
    company_id = fields.Many2one(
        'res.company',
        required=True,
        default=lambda self: self.env.company,
        index=True,
    )
    sale_order_id = fields.Many2one('sale.order', string="Sales order", index=True, copy=False)
    picking_id = fields.Many2one('stock.picking', string="Delivery", index=True, copy=False)
    invoice_id = fields.Many2one('account.move', string="Invoice", index=True, copy=False)
    po_number = fields.Char(string="PO number", index=True, copy=False)
    source_document_type = fields.Char(
        string="Source document type",
        copy=False,
        help="The document type Orderful sent, including types this connector does not import.",
    )
    control_number = fields.Char(
        string="ST02 control number",
        copy=False,
        index=True,
        help="Transaction set control number (ST02). Unique per trading partner.",
    )
    group_control_number = fields.Char(
        string="GS06 control number",
        copy=False,
        index=True,
        help="Functional group control number (GS06). Unique per trading partner.",
    )
    sscc_mark = fields.Char(string="SSCC mark", copy=False, index=True)
    ack_flag = fields.Selection(
        [
            ('accepted_errors', 'Accepted with errors'),
            ('rejected', 'Rejected'),
            ('ambiguous', 'Ambiguous acknowledgement'),
        ],
        string="997 result",
        copy=False,
        index=True,
    )
    error_text = fields.Text(string="Errors", tracking=True)
    error_kind = fields.Selection(
        [
            ('build', 'Build or validation'),
            ('transport', 'Transport'),
        ],
        string="Error kind",
        copy=False,
        help="Build errors must be fixed before a send. Transport errors are from the Orderful call.",
    )
    sending_since = fields.Datetime(
        string="Sending since",
        copy=False,
        help="When the document entered Sending. A stuck send is marked Unknown after the configured number of minutes.",
    )
    prior_message_id = fields.Many2one(
        'dt.edi.message',
        string="Prior attempt",
        copy=False,
        help="The previous payload and control numbers, kept when a rejected document is rebuilt.",
    )
    payload = fields.Text(string="Payload")
    orderful_transaction_id = fields.Char(string="Orderful transaction ID", index=True, copy=False)
    related_message_id = fields.Many2one(
        'dt.edi.message',
        string="Related EDI document",
        copy=False,
        index=True,
        help="A 997 is linked to the outbound document it acknowledges, when the control number matches.",
    )
    orderful_delivery_id = fields.Char(string="Orderful delivery ID", copy=False)
    delivery_state = fields.Selection(
        [
            ('none', 'Not applicable'),
            ('pending', 'Pending'),
            ('skipped_test_mode', 'Not confirmed (test mode)'),
            ('confirmed', 'Confirmed'),
            ('failed', 'Confirmation failed'),
        ],
        string="Retrieval confirmation",
        default='none',
        copy=False,
    )

    _orderful_tx_unique = models.Constraint(
        'unique(orderful_transaction_id)',
        'This Orderful transaction is already stored.',
    )

    def write(self, vals):
        target = vals.get('state')
        if target in ('sent', 'unknown', 'sending', 'rejected'):
            changing = self.filtered(lambda message: message.state != target)
            if changing:
                raise UserError(_(
                    "Only a logged EDI action can mark a document sent or uncertain."
                ))
        if target is not None:
            locked = self.filtered(lambda message: message.state in _LOCKED_STATES and message.state != target)
            if locked:
                raise UserError(_(
                    "A sent or uncertain EDI document cannot be moved to %(state)s. "
                    "Use Force resend or Resolve.",
                    state=target,
                ))
        if 'orderful_transaction_id' in vals and vals.get('orderful_transaction_id') is not False:
            vals = dict(vals)
            vals['orderful_transaction_id'] = self._clean_orderful_id(vals['orderful_transaction_id'])
            for message in self:
                message._ensure_orderful_id_free(vals['orderful_transaction_id'])
        if 'orderful_transaction_id' in vals:
            new_id = vals.get('orderful_transaction_id') or False
            locked = self.filtered(
                lambda message: message.state in ('sent', 'done') and (message.orderful_transaction_id or False) != new_id
            )
            if locked:
                raise UserError(_(
                    "The Orderful transaction id of a sent or uncertain document can only be changed by Resolve or Force resend."
                ))
        try:
            return super().write(vals)
        except psycopg2.IntegrityError as err:
            raise UserError(_(
                "That Orderful transaction id is already stored on another EDI document."
            )) from err

    def _write_unlocked(self, vals):
        """Write a transmission state from a server method.

        RPC cannot call this: the name is private. A context key is not
        consulted, so a client cannot bypass the lock or skip the chatter line
        the caller posts before this write.
        """
        if vals.get('orderful_transaction_id'):
            for message in self:
                message._ensure_orderful_id_free(vals['orderful_transaction_id'])
        try:
            return super().write(vals)
        except psycopg2.IntegrityError as err:
            raise UserError(_(
                "That Orderful transaction id is already stored on another EDI document."
            )) from err

    def _caller_commit_is_forbidden(self):
        return getattr(self.env.cr.commit, '__name__', '') == 'forbidden'

    def _publish_ingest_cursor(self):
        """Commit this ingest cursor after the row exists and before approve.

        The public fetch action does not call this on the request cursor. It
        runs the ingest on a registry cursor, and only that cursor is committed.
        The test cursor refuses commit, so a test rollback still drops the row.
        """
        if self._caller_commit_is_forbidden():
            return
        self.env.flush_all()
        self.env.cr.commit()

    def _durable_write(self, vals, chatter=None):
        """Record a transmission state without committing the caller's transaction.

        A registry cursor updates the row when it is already committed, then
        commits only that cursor. A row that exists only in the caller's
        transaction is updated there and left uncommitted, which keeps tests
        and savepoints intact.
        """
        self.ensure_one()
        if self._registry_cursor_apply(vals, chatter):
            self.invalidate_recordset()
            return
        self._write_unlocked(vals)
        if chatter:
            self.message_post(body=escape(chatter))

    def _registry_cursor_apply(self, vals, chatter):
        from odoo.api import Environment
        registry = self.env.registry
        cr = registry.cursor()
        try:
            cr.execute("SET lock_timeout = '5s'")
            cr.execute("SELECT id FROM dt_edi_message WHERE id = %s", [self.id])
            if not cr.fetchone():
                cr.rollback()
                return False
            env = Environment(cr, self.env.uid, {})
            message = env['dt.edi.message'].browse(self.id)
            try:
                message._write_unlocked(vals)
                if chatter:
                    message.message_post(body=escape(chatter))
                cr.commit()
            except psycopg2.IntegrityError as err:
                cr.rollback()
                raise UserError(_(
                    "That Orderful transaction id is already stored on another EDI document."
                )) from err
            return True
        except UserError:
            raise
        except Exception:
            cr.rollback()
            raise
        finally:
            cr.close()

    def _clean_orderful_id(self, value):
        """Return a trimmed Orderful id, or raise when it is not safe to store."""
        text = (value or '').strip()
        if not text:
            raise UserError(_("Enter the Orderful transaction id. It cannot be empty."))
        if not _ORDERFUL_ID.fullmatch(text):
            raise UserError(_(
                "The Orderful transaction id must be 1 to 64 characters from letters, digits, or . _ : - and cannot contain spaces or markup."
            ))
        return text

    def _ensure_orderful_id_free(self, transaction_id):
        clash = self.search([
            ('orderful_transaction_id', '=', transaction_id),
            ('id', '!=', self.id),
        ], limit=1)
        if clash:
            raise UserError(_(
                "Orderful transaction %(tx)s is already stored on %(name)s.",
                tx=transaction_id,
                name=clash.display_name,
            ))

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            if not vals.get('name') or vals.get('name') == _('New'):
                vals['name'] = self.env['ir.sequence'].next_by_code('dt.edi.message') or _('EDI')
        return super().create(vals_list)

    def _check_edi_manager(self):
        user = self.env.user
        if user.has_group('dt_edi_orderful.group_edi_manager') or user.has_group('base.group_system'):
            return
        raise AccessError(_("Only an EDI manager can send, fetch, or change EDI transmissions."))

    def _set_error(self, errors, kind='build'):
        if isinstance(errors, str):
            lines = [errors]
        else:
            lines = [str(error) for error in errors if error]
        text = '\n'.join(lines)
        self._write_unlocked({'state': 'error', 'error_text': text, 'error_kind': kind})
        body = Markup('<br/>').join(escape(line) for line in lines) if lines else ''
        if body:
            self.message_post(body=body)

    def _send_notice(self, notice):
        """Show a send result without raising.

        A UserError would roll back the request, including the Error or Unknown
        state just written, and a timed-out POST could then be sent again.
        """
        level, title, text = notice
        return {
            'type': 'ir.actions.client',
            'tag': 'display_notification',
            'params': {
                'title': title,
                'message': text,
                'type': level,
                'sticky': level == 'danger',
            },
        }

    def action_send(self):
        """Send ready outbound documents. Blocked in Test mode. Idempotent once an Orderful id is stored.

        Each outcome is stored on a registry cursor. This action does not commit
        the caller's transaction, so a later failure cannot roll back a document
        Orderful already accepted and cannot commit the caller's other work.
        """
        self._check_edi_manager()
        notices = []
        for message in self:
            notice = message._send_one()
            if notice:
                notices.append(notice)
        if len(self) == 1 and notices:
            return self._send_notice(notices[0])
        return True

    def _prepare_send(self, force=False):
        """Raise before any state change when this document must not be posted.

        Returns the JSON body. Every check that can fail without a POST lives
        here: Test mode, a disabled document, a missing payload, and a missing
        sender id.
        """
        self.ensure_one()
        self._check_edi_manager()
        if self.direction != 'out':
            raise UserError(_("Only outbound documents can be sent."))
        if force:
            if self.state == 'sending':
                raise UserError(_("This document is already being sent."))
            if self.state == 'rejected':
                raise UserError(_(
                    "A rejected document has to be rebuilt so it gets a new control number. "
                    "Force resend would send the rejected payload again."
                ))
            if self.state not in ('sent', 'unknown', 'done'):
                raise UserError(_("Force resend is only for a sent or uncertain outbound document."))
        else:
            if self.state == 'sending':
                raise UserError(_("This document is already being sent."))
            if self.state == 'unknown':
                raise UserError(_(
                    "The previous send may have reached Orderful. Use Force resend, which is logged, instead of sending again."
                ))
            if self.orderful_transaction_id and self.state == 'sent':
                return None
            if self.state not in ('ready', 'error'):
                raise UserError(_("Only a ready or failed outbound document can be sent."))
        trading = self.trading_partner_id
        if not trading or not trading.document_enabled(self.document_type):
            raise UserError(_(
                "%(document)s is not enabled for this trading partner.",
                document=dict(self._fields['document_type'].selection).get(self.document_type, self.document_type),
            ))
        if not self.payload:
            raise UserError(_("This document has no payload to send."))
        client = OrderfulClient(self.env)
        if client.test_mode():
            raise UserError(_("Test mode is on. Nothing was sent to Orderful."))
        if not client.params()['sender_id']:
            raise UserError(_("Set the Orderful sender ID in Settings before sending."))
        try:
            body = json.loads(self.payload)
        except json.JSONDecodeError as err:
            raise UserError(_("The payload is not valid JSON: %s") % err) from err
        return body

    def _send_one(self):
        """Send one document.

        Returns None after a successful POST. Returns ``(level, title, text)``
        when the result is stored on the message. Pre-POST failures raise and
        leave the state unchanged.
        """
        self.ensure_one()
        if self.orderful_transaction_id and self.state == 'sent':
            note = _("Orderful transaction %s was not sent again.") % self.orderful_transaction_id
            self.message_post(body=escape(note))
            return ('warning', _('Already sent'), note)
        body = self._prepare_send()
        self._refuse_build_errors()
        if not self._claim_for_send(('ready', 'error')):
            raise UserError(_("This document is already being sent."))
        return self._post_prepared(body)

    def _claim_for_send(self, allowed_states):
        """Atomically move the document to Sending. Only one caller wins.

        The compare-and-swap runs on a registry cursor when the row is already
        committed, so two RPC calls cannot both POST. A lock wait over five
        seconds is a friendly error, not a traceback.
        """
        self.ensure_one()
        self.env.flush_all()
        from psycopg2.errors import LockNotAvailable
        cr = self.env.registry.cursor()
        try:
            cr.execute("SET lock_timeout = '%s'" % _SEND_LOCK_TIMEOUT)
            try:
                cr.execute(
                    """UPDATE dt_edi_message
                          SET state = 'sending',
                              error_text = %s,
                              sending_since = (NOW() AT TIME ZONE 'UTC')
                        WHERE id = %s
                          AND state IN %s
                    RETURNING id""",
                    (_("A send to Orderful has started."), self.id, tuple(allowed_states)),
                )
            except LockNotAvailable:
                cr.rollback()
                raise UserError(_("This document is locked by another send. Wait a few seconds and try again."))
            won = bool(cr.fetchone())
            if won:
                cr.commit()
                self.invalidate_recordset()
                return True
            cr.execute("SELECT 1 FROM dt_edi_message WHERE id = %s", [self.id])
            visible = bool(cr.fetchone())
            cr.rollback()
        finally:
            cr.close()
        if visible:
            return False
        return self._claim_for_send_local(allowed_states)

    def _claim_for_send_local(self, allowed_states):
        """Claim a row that exists only in this transaction."""
        from psycopg2.errors import LockNotAvailable
        try:
            self.env.cr.execute(
                "SELECT state FROM dt_edi_message WHERE id = %s FOR UPDATE NOWAIT",
                [self.id],
            )
        except LockNotAvailable:
            raise UserError(_("This document is locked by another send. Wait a few seconds and try again."))
        row = self.env.cr.fetchone()
        if not row or row[0] not in allowed_states:
            return False
        self._write_unlocked({
            'state': 'sending',
            'error_text': _("A send to Orderful has started."),
            'sending_since': fields.Datetime.now(),
        })
        return True

    def _post_prepared(self, body):
        """POST a body that already passed the pre-checks and the send claim.

        A failure before the request is written becomes Error. Anything after
        the POST has started becomes Unknown. The row stays locked until that
        result is stored, so Mark Unknown cannot run in the middle of the POST.
        """
        self.ensure_one()
        lock_cr = self._lock_send_row()
        try:
            client = OrderfulClient(self.env)
            try:
                transaction_id = client.create_transaction(body, message=self)
            except OrderfulUncertain as err:
                return self._finish_unknown(str(err), lock_cr)
            except UserError as err:
                if client.test_mode():
                    raise
                return self._finish_error(str(err), lock_cr)
            except Exception as err:
                return self._finish_unknown(
                    _("The Orderful response could not be read: %s") % err, lock_cr,
                )
            try:
                transaction_id = self._clean_orderful_id(transaction_id)
                self._ensure_orderful_id_free(transaction_id)
            except UserError as err:
                return self._finish_unknown(str(err), lock_cr)
            self._write_send_result({
                'state': 'sent',
                'orderful_transaction_id': transaction_id,
                'error_text': False,
                'error_kind': False,
                'sending_since': False,
            }, _("Sent to Orderful as transaction %s.") % transaction_id, lock_cr)
            return None
        finally:
            if lock_cr is not None:
                lock_cr.close()

    def _lock_send_row(self):
        """Lock a committed row on its own cursor for the whole POST.

        An uncommitted test row is locked on the caller cursor instead. The
        returned cursor is None in that case.
        """
        from psycopg2.errors import LockNotAvailable
        cr = self.env.registry.cursor()
        try:
            cr.execute("SELECT id FROM dt_edi_message WHERE id = %s FOR UPDATE", [self.id])
            if cr.fetchone():
                return cr
            cr.rollback()
        except Exception:
            cr.rollback()
            cr.close()
            raise
        cr.close()
        try:
            self.env.cr.execute(
                "SELECT id FROM dt_edi_message WHERE id = %s FOR UPDATE NOWAIT",
                [self.id],
            )
        except LockNotAvailable:
            raise UserError(_("This document is locked by another send. Wait a few seconds and try again."))
        return None

    def _write_send_result(self, vals, chatter, lock_cr):
        """Store a send result on the cursor that holds the row lock."""
        if lock_cr is None:
            self._durable_write(vals, chatter=chatter)
            return
        from odoo.api import Environment
        env = Environment(lock_cr, self.env.uid, {})
        message = env['dt.edi.message'].browse(self.id)
        message._write_unlocked(vals)
        if chatter:
            message.message_post(body=escape(chatter))
        lock_cr.commit()
        self.invalidate_recordset()

    def _finish_unknown(self, text, lock_cr=None):
        self._write_send_result({
            'state': 'unknown',
            'error_text': text,
            'error_kind': 'transport',
            'sending_since': False,
        }, text, lock_cr)
        return ('warning', _('Send uncertain'), text)

    def _finish_error(self, text, lock_cr=None):
        self._write_send_result({
            'state': 'error',
            'error_text': text,
            'error_kind': 'transport',
            'sending_since': False,
        }, text, lock_cr)
        return ('danger', _('Orderful send failed'), text)

    def _refuse_build_errors(self):
        """Re-check the payload before a POST. A build error never reaches Orderful.

        The state is left as it is. A sent or unknown document still needs
        Force resend, and a ready document stays ready.
        """
        self.ensure_one()
        errors = self._collect_build_errors()
        if not errors:
            return
        text = '\n'.join(str(error) for error in errors)
        raise UserError(_(
            "This document was not sent. Fix the build errors first.\n%s",
            text,
        ))

    def _collect_build_errors(self):
        """Return fatal build errors for the linked business document."""
        self.ensure_one()
        safe = self.sudo()
        trading = safe.trading_partner_id
        try:
            if self.document_type == '855' and safe.sale_order_id:
                _transaction_set, errors, _po = safe._compose_855(safe.sale_order_id, trading)
            elif self.document_type == '856' and safe.picking_id:
                _transaction_set, errors, _po = safe._compose_856(
                    safe.picking_id, safe.sale_order_id, trading, allocate_sscc=False,
                )
            elif self.document_type == '810' and safe.invoice_id:
                orders = safe.invoice_id.invoice_line_ids.sale_line_ids.order_id
                _transaction_set, errors, _po = safe._compose_810(safe.invoice_id, orders, trading)
            else:
                return []
        except AccessError as err:
            raise UserError(_(
                "This EDI document was not sent because the linked sales order, delivery, or invoice is not readable. %s",
                err,
            )) from err
        return [error for error in errors if not str(error).startswith('Warning:')]

    def action_resend(self):
        """Resend a document that is still ready or in error. Sent and unknown documents need Force resend."""
        return self.action_send()

    def action_force_resend(self):
        """Send again after an explicit confirmation. The confirmation is posted on the chatter."""
        self._check_edi_manager()
        notice = None
        for message in self:
            body = message._prepare_send(force=True)
            message._refuse_build_errors()
            old = message.orderful_transaction_id or _('(none)')
            if not message._claim_for_send(('sent', 'unknown', 'done')):
                raise UserError(_("This document is already being sent."))
            message._durable_write({
                'orderful_transaction_id': False,
            }, chatter=_(
                "Force resend confirmed by %(user)s. Previous Orderful id: %(old)s. "
                "Orderful does not offer a dedupe lookup, so this can create a second transaction if the previous send arrived.",
                user=self.env.user.display_name,
                old=old,
            ))
            notice = message._post_prepared(body)
        if len(self) == 1 and notice:
            return self._send_notice(notice)
        return True

    def action_retry(self):
        """Retry a failed inbound import locally, or retry a failed outbound send."""
        self._check_edi_manager()
        notice = None
        for message in self:
            if message.direction == 'in' and message.document_type == '850':
                message._process_850()
            elif message.direction == 'out':
                if message.state == 'unknown':
                    raise UserError(_(
                        "The previous send may have reached Orderful. Use Force resend, which is logged, instead of retrying."
                    ))
                if message.state != 'error':
                    raise UserError(_("Only a failed outbound document can be retried. A sent document stays sent."))
                notice = message._send_one()
            else:
                raise UserError(_("This document cannot be retried."))
        if len(self) == 1 and notice:
            return self._send_notice(notice)
        return True

    def action_mark_unknown(self):
        """Move a stuck Sending document to Unknown. It is not sent again."""
        self._check_edi_manager()
        for message in self:
            message._mark_stuck_sending(manual=True)
        return True

    def _sending_timeout_minutes(self):
        """Minutes before a Sending document is stuck. Invalid values use 10."""
        raw = self.env['ir.config_parameter'].sudo().get_param('dt_edi_orderful.sending_timeout_minutes')
        if raw in (False, None, ''):
            return 10
        try:
            minutes = int(str(raw).strip())
        except (TypeError, ValueError):
            minutes = None
        if minutes is None or minutes < 1 or minutes > 1440:
            _logger.warning(
                "dt_edi_orderful.sending_timeout_minutes=%r is not an integer between 1 and 1440; using 10.",
                raw,
            )
            return 10
        return minutes

    def _send_row_is_locked(self):
        """True when another transaction holds this row, as a send does during POST."""
        from psycopg2.errors import LockNotAvailable
        try:
            self.env.cr.execute('SAVEPOINT dt_edi_send_lock')
            self.env.cr.execute(
                "SELECT id FROM dt_edi_message WHERE id = %s FOR UPDATE NOWAIT",
                [self.id],
            )
            self.env.cr.execute('ROLLBACK TO SAVEPOINT dt_edi_send_lock')
            return False
        except LockNotAvailable:
            self.env.cr.execute('ROLLBACK TO SAVEPOINT dt_edi_send_lock')
            return True

    def _mark_stuck_sending(self, manual=False):
        """Move one Sending document to Unknown when it is stuck and not in flight."""
        self.ensure_one()
        if self.direction != 'out' or self.state != 'sending':
            if manual:
                raise UserError(_("Only a document stuck in Sending can be marked Unknown."))
            return False
        if self._send_row_is_locked():
            if manual:
                raise UserError(_(
                    "A send is still in progress. Mark Unknown was refused so the document is not sent twice."
                ))
            return False
        minutes = self._sending_timeout_minutes()
        deadline = fields.Datetime.now() - timedelta(minutes=minutes)
        since = self.sending_since
        if since and since >= deadline:
            if manual:
                raise UserError(_(
                    "This send started less than %(minutes)s minutes ago. Mark Unknown is only for a stuck send.",
                    minutes=minutes,
                ))
            return False
        if not since and not manual and (not self.write_date or self.write_date >= deadline):
            return False
        note = _(
            "Marked Unknown by %(user)s. The previous send may have reached Orderful. It was not sent again.",
            user=self.env.user.display_name,
        ) if manual else _(
            "This send was left in Sending and was marked Unknown. It was not sent again.",
        )
        self._durable_write({
            'state': 'unknown',
            'error_kind': 'transport',
            'sending_since': False,
            'error_text': note,
        }, chatter=note)
        return True

    @api.model
    def _recover_stuck_sending(self):
        """Move Sending documents older than the configured minutes to Unknown.

        A missing claim timestamp uses write_date. A row locked by a send that
        is still in flight is left alone. Nothing is sent again.
        """
        minutes = self._sending_timeout_minutes()
        deadline = fields.Datetime.now() - timedelta(minutes=minutes)
        stuck = self.sudo().search([
            ('state', '=', 'sending'),
            '|',
            '&', ('sending_since', '=', False), ('write_date', '<', deadline),
            '&', ('sending_since', '!=', False), ('sending_since', '<', deadline),
        ])
        recovered = self.browse()
        for message in stuck:
            if message._mark_stuck_sending(manual=False):
                recovered |= message
        return recovered

    def action_resolve_sent(self):
        """Mark an uncertain document as sent without calling Orderful.

        The Orderful id must already be on the document, and it is checked
        before the state changes.
        """
        self._check_edi_manager()
        for message in self:
            if message.direction != 'out' or message.state != 'unknown':
                raise UserError(_("Only an uncertain outbound document can be marked as sent."))
            tx = message._clean_orderful_id(message.orderful_transaction_id)
            message._ensure_orderful_id_free(tx)
            message._durable_write({
                'state': 'sent',
                'orderful_transaction_id': tx,
                'error_text': False,
            }, chatter=_(
                "Resolved by %(user)s: marked as sent. Orderful transaction %(tx)s was recorded.",
                user=self.env.user.display_name,
                tx=tx,
            ))
        return True

    def action_resolve_not_sent(self):
        """Mark an uncertain document as not sent so a normal Send is allowed."""
        self._check_edi_manager()
        for message in self:
            if message.direction != 'out' or message.state != 'unknown':
                raise UserError(_("Only an uncertain outbound document can be marked as not sent."))
            old = message.orderful_transaction_id or _('(none)')
            message._durable_write({
                'state': 'ready',
                'error_text': False,
                'orderful_transaction_id': False,
            }, chatter=_(
                "Resolved by %(user)s: marked as not sent. Previous Orderful id: %(old)s. A normal send is allowed again.",
                user=self.env.user.display_name,
                old=old,
            ))
        return True

    @api.model
    def action_fetch_inbound_850(self):
        self._check_edi_manager()
        self.cron_fetch_inbound_850()
        return {
            'type': 'ir.actions.client',
            'tag': 'display_notification',
            'params': {
                'title': _('Fetch finished'),
                'message': _('Inbound 850s were fetched. Test mode does not send a retrieval confirmation.'),
                'type': 'success',
                'sticky': False,
            },
        }

    @api.model
    def cron_fetch_inbound_850(self):
        """Pull the Orderful poller bucket. Callable by the cron user or an EDI manager only."""
        self._check_edi_manager()
        self._recover_stuck_sending()
        client = OrderfulClient(self.env)
        transactions = client.fetch_inbound()
        for transaction in transactions:
            try:
                self._ingest_inbound_transaction(transaction, client)
            except Exception:
                _logger.exception("Orderful inbound item failed and the rest of the batch continued")
        return True

    def _dt_edi_auto_send(self):
        """Hook for automatic sending. The system parameter defaults to off.

        Test mode still refuses the HTTP call. A user who is not an EDI manager
        does not send, even when the parameter is on. TODO: a dedicated EDI user
        can replace that check once automatic sending is adopted.
        """
        self.ensure_one()
        client = OrderfulClient(self.env)
        if not client.auto_send_enabled() or self.state != 'ready':
            return False
        user = self.env.user
        if not (user.has_group('dt_edi_orderful.group_edi_manager') or user.has_group('base.group_system')):
            self.message_post(body=escape(_(
                "Automatic sending is on, but this user is not an EDI manager. The document stays Ready."
            )))
            return False
        if client.test_mode():
            self.message_post(body=escape(_(
                "Automatic sending is on, but Test mode is on. The document stays Ready."
            )))
            return False
        message_id = self.id
        uid = self.env.uid
        registry = self.env.registry
        context = {
            key: value for key, value in self.env.context.items()
            if key != 'dt_edi_ingest_inline'
        }

        def _send_after_commit():
            cr = registry.cursor()
            try:
                from odoo.api import Environment
                env = Environment(cr, uid, context)
                message = env['dt.edi.message'].browse(message_id)
                if message.exists() and message.state == 'ready':
                    message._send_one()
                cr.commit()
            except Exception:
                cr.rollback()
                _logger.exception("Automatic EDI send failed after commit for message %s", message_id)
            finally:
                cr.close()

        self.env.cr.postcommit.add(_send_after_commit)
        return True
