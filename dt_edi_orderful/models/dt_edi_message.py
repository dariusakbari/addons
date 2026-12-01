# License OPL-1. See the module manifest license key.
import json
import logging

from markupsafe import Markup, escape

from odoo import _, api, fields, models
from odoo.exceptions import AccessError, UserError

from odoo.addons.dt_edi_orderful.services.client import OrderfulClient, OrderfulUncertain

_LOCKED_STATES = ('sent', 'done', 'unknown')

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
            ('unknown', 'Unknown'),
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
    control_number = fields.Char(string="Control number", copy=False)
    error_text = fields.Text(string="Errors", tracking=True)
    payload = fields.Text(string="Payload")
    orderful_transaction_id = fields.Char(string="Orderful transaction ID", index=True, copy=False)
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
        if target in ('draft', 'ready', 'received', 'error'):
            locked = self.filtered(lambda message: message.state in _LOCKED_STATES)
            if locked:
                raise UserError(_(
                    "A sent or uncertain EDI document cannot be moved back to %(state)s. "
                    "Use Force resend or Resolve.",
                    state=target,
                ))
        return super().write(vals)

    def _write_unlocked(self, vals):
        """Write a transmission state from a server method.

        RPC cannot call this: the name is private. A context key is not
        consulted, so a client cannot bypass the lock or skip the chatter line
        the caller posts before this write.
        """
        return super().write(vals)

    def _commit_durable(self):
        """Commit work that an external system has already been told about.

        The test cursor refuses commit. Production cron and RPC cursors do not,
        so a later rollback cannot drop a row Orderful has accepted or a
        retrieval Orderful has been asked to forget.
        """
        self.env.flush_all()
        commit = self.env.cr.commit
        # Odoo's test cursor replaces commit with a function that raises.
        # Production and a cursor opened beside the test still commit for real.
        if getattr(commit, '__name__', '') == 'forbidden':
            return
        commit()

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

    def _set_error(self, errors):
        if isinstance(errors, str):
            lines = [errors]
        else:
            lines = [str(error) for error in errors if error]
        text = '\n'.join(lines)
        self.write({'state': 'error', 'error_text': text})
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

        Each document is committed after its POST outcome. A later failure in
        the same RPC call cannot roll back a document Orderful already accepted.
        """
        self._check_edi_manager()
        notices = []
        for message in self:
            try:
                notice = message._send_one()
            except UserError:
                self._commit_durable()
                raise
            self._commit_durable()
            if notice:
                notices.append(notice)
        if len(self) == 1 and notices:
            return self._send_notice(notices[0])
        return True

    def _send_one(self):
        """Send one document.

        Returns None after a successful POST. Returns ``(level, title, text)``
        when the result must stay on the message: a network failure is Error,
        and a POST timeout is Unknown. Those results are not raised, so the
        state is kept when the caller commits.
        """
        self.ensure_one()
        self._check_edi_manager()
        if self.direction != 'out':
            raise UserError(_("Only outbound documents can be sent."))
        self.env.cr.execute('SELECT id FROM dt_edi_message WHERE id = %s FOR UPDATE', [self.id])
        self.invalidate_recordset()
        if self.state == 'unknown':
            raise UserError(_(
                "The previous send may have reached Orderful. Use Force resend, which is logged, instead of sending again."
            ))
        if self.orderful_transaction_id and self.state == 'sent':
            note = _("Orderful transaction %s was not sent again.") % self.orderful_transaction_id
            self.message_post(body=escape(note))
            return ('warning', _('Already sent'), note)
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
        try:
            body = json.loads(self.payload)
        except json.JSONDecodeError as err:
            text = _("The payload is not valid JSON: %s") % err
            self._set_error(text)
            return ('danger', _('Orderful send failed'), text)
        try:
            transaction_id = client.create_transaction(body, message=self)
        except OrderfulUncertain as err:
            self.write({'state': 'unknown', 'error_text': str(err)})
            self.message_post(body=escape(str(err)))
            return ('warning', _('Send uncertain'), str(err))
        except UserError as err:
            if client.test_mode():
                raise
            self._set_error(str(err))
            return ('danger', _('Orderful send failed'), str(err))
        except Exception as err:
            text = _("Could not reach Orderful: %s") % err
            self._set_error(text)
            return ('danger', _('Orderful send failed'), text)
        self.write({
            'state': 'sent',
            'orderful_transaction_id': transaction_id,
            'error_text': False,
        })
        self.message_post(body=escape(_("Sent to Orderful as transaction %s.") % transaction_id))
        return None

    def action_resend(self):
        """Resend a document that is still ready or in error. Sent and unknown documents need Force resend."""
        return self.action_send()

    def action_force_resend(self):
        """Send again after an explicit confirmation. The confirmation is posted on the chatter."""
        self._check_edi_manager()
        notice = None
        for message in self:
            if message.direction != 'out' or message.state not in _LOCKED_STATES:
                raise UserError(_("Force resend is only for a sent or uncertain outbound document."))
            message.message_post(body=escape(_(
                "Force resend confirmed by %(user)s. Orderful does not offer a dedupe lookup, so this can create a second transaction if the previous send arrived.",
                user=self.env.user.display_name,
            )))
            message._write_unlocked({'state': 'ready', 'error_text': False})
            try:
                notice = message._send_one()
            except UserError:
                self._commit_durable()
                raise
            self._commit_durable()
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
            self._commit_durable()
        if len(self) == 1 and notice:
            return self._send_notice(notice)
        return True

    def action_resolve_sent(self):
        """Mark an uncertain document as sent without calling Orderful.

        The Orderful transaction id already on the document, if a manager typed
        one, is kept. The decision is posted on the chatter.
        """
        self._check_edi_manager()
        for message in self:
            if message.direction != 'out' or message.state != 'unknown':
                raise UserError(_("Only an uncertain outbound document can be marked as sent."))
            tx = (message.orderful_transaction_id or '').strip()
            detail = (
                _("Orderful transaction %s was recorded.") % tx
                if tx else _("No Orderful transaction id was entered.")
            )
            message.message_post(body=escape(_(
                "Resolved by %(user)s: marked as sent. %(detail)s",
                user=self.env.user.display_name,
                detail=detail,
            )))
            message._write_unlocked({'state': 'sent', 'error_text': False})
        return True

    def action_resolve_not_sent(self):
        """Mark an uncertain document as not sent so a normal Send is allowed."""
        self._check_edi_manager()
        for message in self:
            if message.direction != 'out' or message.state != 'unknown':
                raise UserError(_("Only an uncertain outbound document can be marked as not sent."))
            message.message_post(body=escape(_(
                "Resolved by %(user)s: marked as not sent. A normal send is allowed again.",
                user=self.env.user.display_name,
            )))
            message._write_unlocked({
                'state': 'ready',
                'error_text': False,
                'orderful_transaction_id': False,
            })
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
        try:
            notice = self._send_one()
        except Exception as err:
            # The message was created before the send. Keep it even when the
            # HTTP call fails, including when the caller is inside a savepoint.
            if self.state == 'ready':
                self._set_error(_("Automatic send failed: %s") % err)
            elif not self.error_text:
                self.message_post(body=escape(str(err)))
            return False
        if notice or self.state in ('error', 'unknown'):
            return False
        return True
