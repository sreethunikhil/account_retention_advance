from odoo import api, fields, models, Command, _
from odoo.exceptions import UserError, ValidationError


class Company(models.Model):
    _inherit = 'res.company'

    retention_account_id = fields.Many2one(
        'account.account', check_company=True,
        domain="[('account_type', '=', 'asset_current'), ('reconcile', '=', True)]")
    retention_percent = fields.Float(default=10)
    retention_journal_id = fields.Many2one(
        'account.journal', check_company=True, domain="[('type', '=', 'general')]")

    @api.constrains('retention_percent', 'retention_account_id', 'retention_journal_id')
    def _check_contract_settings(self):
        for company in self:
            if not 0 <= company.retention_percent <= 100:
                raise ValidationError(_('Retention must be between 0 and 100%.'))
            account = company.retention_account_id
            if account and (account.account_type != 'asset_current' or not account.reconcile):
                raise ValidationError(_('Retention requires a reconcilable current asset account.'))
            if company.retention_journal_id and company.retention_journal_id.type != 'general':
                raise ValidationError(_('Choose a miscellaneous adjustment journal.'))


class Settings(models.TransientModel):
    _inherit = 'res.config.settings'
    retention_account_id = fields.Many2one(related='company_id.retention_account_id', readonly=False)
    retention_percent = fields.Float(related='company_id.retention_percent', readonly=False)
    retention_journal_id = fields.Many2one(related='company_id.retention_journal_id', readonly=False)


class Payment(models.Model):
    _inherit = 'account.payment'
    contract_order_id = fields.Many2one('sale.order', check_company=True, copy=False)
    contract_is_advance = fields.Boolean(copy=False)

    @api.constrains('contract_order_id', 'partner_id', 'contract_is_advance', 'payment_type', 'partner_type')
    def _check_contract_payment(self):
        for payment in self.filtered('contract_is_advance'):
            if payment.payment_type != 'inbound' or payment.partner_type != 'customer':
                raise ValidationError(_('An advance must be an incoming customer payment.'))
            if payment.contract_order_id and payment.contract_order_id.partner_id.commercial_partner_id != payment.partner_id.commercial_partner_id:
                raise ValidationError(_('The advance and sales order must belong to the same customer.'))

    def _contract_check_outstanding(self):
        for payment in self.filtered(lambda p: p.contract_is_advance and not p.move_id):
            if not payment.outstanding_account_id and payment.payment_method_line_id.payment_account_id:
                payment._compute_outstanding_account_id()
            if not payment.outstanding_account_id:
                raise UserError(_(
                    'Cannot confirm contract advance %(payment)s: configure an Outstanding Receipts '
                    'account on journal %(journal)s, Incoming Payments, payment method %(method)s. '
                    'A contract advance needs a posted journal entry for invoice recovery.',
                    payment=payment.display_name, journal=payment.journal_id.display_name,
                    method=payment.payment_method_line_id.display_name,
                ))

    def action_post(self):
        self._contract_check_outstanding()
        return super().action_post()

    def _generate_journal_entry(self, write_off_line_vals=None, force_balance=None, line_ids=None):
        self._contract_check_outstanding()
        return super()._generate_journal_entry(write_off_line_vals, force_balance, line_ids)

    def write(self, vals):
        if {'contract_order_id', 'contract_is_advance', 'partner_id'} & vals.keys():
            if self.env['contract.retention.event'].search_count([('payment_id', 'in', self.ids)]):
                raise UserError(_('An allocated advance cannot be reassigned.'))
        return super().write(vals)


class Event(models.Model):
    _name = 'contract.retention.event'
    _description = 'Contract accounting event'
    _check_company_auto = True
    _order = 'date, id'

    company_id = fields.Many2one('res.company', required=True, index=True)
    currency_id = fields.Many2one(related='company_id.currency_id')
    partner_id = fields.Many2one('res.partner', required=True, index=True)
    order_id = fields.Many2one('sale.order', check_company=True, index=True)
    invoice_id = fields.Many2one('account.move', check_company=True, required=True, ondelete='restrict')
    entry_id = fields.Many2one('account.move', check_company=True, required=True, ondelete='restrict')
    source_line_id = fields.Many2one('account.move.line', check_company=True, ondelete='restrict')
    target_line_id = fields.Many2one('account.move.line', check_company=True, ondelete='restrict')
    payment_id = fields.Many2one('account.payment', check_company=True)
    date = fields.Date(required=True, index=True)
    kind = fields.Selection([
        ('hold', 'Retention held'), ('release', 'Retention released'),
        ('recover', 'Advance recovered')], required=True)
    amount = fields.Monetary(required=True, help='Signed amount in company currency')
    document_currency_id = fields.Many2one('res.currency', required=True)
    document_amount = fields.Monetary(currency_field='document_currency_id', required=True)
    reversal_of_id = fields.Many2one('contract.retention.event', ondelete='restrict', check_company=True)
    reversal_ids = fields.One2many('contract.retention.event', 'reversal_of_id')


class Move(models.Model):
    _inherit = 'account.move'

    contract_order_id = fields.Many2one('sale.order', check_company=True, copy=False)
    retention_percent = fields.Float(copy=False, default=lambda s: s.env.company.retention_percent)
    retention_handover = fields.Date(copy=False)
    advance_payment_id = fields.Many2one('account.payment', check_company=True, copy=False)
    advance_method = fields.Selection([('percent', 'Percentage'), ('fixed', 'Fixed amount')], default='percent', copy=False)
    advance_percent = fields.Float(copy=False)
    advance_fixed = fields.Monetary(copy=False)
    contract_refund_retention = fields.Monetary(copy=False, readonly=True)
    contract_refund_advance = fields.Monetary(copy=False, readonly=True)
    contract_refund_ready = fields.Boolean(copy=False, readonly=True)
    retention_amount = fields.Monetary(compute='_compute_contract_amounts', recursive=True)
    advance_amount = fields.Monetary(compute='_compute_contract_amounts', recursive=True)
    contract_payable = fields.Monetary(compute='_compute_contract_amounts', recursive=True)
    contract_events = fields.One2many('contract.retention.event', 'invoice_id', copy=False)

    @api.depends('amount_untaxed', 'amount_total', 'retention_percent', 'advance_percent',
                 'advance_fixed', 'advance_method', 'advance_payment_id', 'currency_id',
                 'move_type', 'state', 'contract_refund_ready', 'contract_refund_retention',
                 'contract_refund_advance', 'reversed_entry_id', 'reversed_entry_id.retention_amount',
                 'reversed_entry_id.advance_amount', 'reversed_entry_id.amount_untaxed')
    def _compute_contract_amounts(self):
        for move in self:
            currency = move.currency_id or move.company_id.currency_id
            origin = move.reversed_entry_id
            if move.move_type == 'out_refund' and move.state == 'posted' and move.contract_refund_ready:
                move.retention_amount = move.contract_refund_retention
                move.advance_amount = move.contract_refund_advance
            elif move.move_type == 'out_refund' and origin.move_type == 'out_invoice' and origin.amount_untaxed:
                ratio = move.amount_untaxed / origin.amount_untaxed
                move.retention_amount = currency.round(origin.retention_amount * ratio)
                move.advance_amount = currency.round(origin.advance_amount * ratio)
            elif move.move_type == 'out_invoice':
                move.retention_amount = currency.round(move.amount_untaxed * move.retention_percent / 100)
                move.advance_amount = currency.round((
                    move.amount_untaxed * move.advance_percent / 100
                    if move.advance_method == 'percent' else move.advance_fixed
                ) if move.advance_payment_id else 0)
            else:
                move.retention_amount = move.advance_amount = 0
            move.contract_payable = currency.round(move.amount_total - move.retention_amount - move.advance_amount)

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            if 'retention_percent' not in vals:
                company = self.env['res.company'].browse(vals.get('company_id')) or self.env.company
                move_type = vals.get('move_type', self.env.context.get('default_move_type', 'entry'))
                vals['retention_percent'] = company.retention_percent if move_type == 'out_invoice' else 0
        return super().create(vals_list)

    @api.onchange('company_id')
    def _onchange_retention_default(self):
        self.retention_percent = self.company_id.retention_percent

    def write(self, vals):
        protected = {'contract_order_id', 'retention_percent', 'retention_handover',
                     'advance_payment_id', 'advance_method', 'advance_percent', 'advance_fixed',
                     'contract_refund_retention', 'contract_refund_advance', 'contract_refund_ready'}
        if protected & vals.keys() and any(m.state == 'posted' for m in self):
            raise UserError(_('Reset the invoice to draft before changing contract deductions.'))
        return super().write(vals)

    def _contract_lock(self, lines):
        if lines:
            lines.flush_recordset()
            self.env.cr.execute('SELECT id FROM account_move_line WHERE id IN %s ORDER BY id FOR UPDATE', [tuple(lines.ids)])
            lines.invalidate_recordset(['amount_residual', 'amount_residual_currency', 'reconciled'])

    def _contract_lock_invoices(self):
        if self:
            self.flush_recordset()
            self.env.cr.execute('SELECT id FROM account_move WHERE id IN %s ORDER BY id FOR UPDATE', [tuple(self.ids)])
            self.invalidate_recordset(['contract_events'])

    def _contract_check_date(self, date):
        self.ensure_one()
        if self.company_id._get_lock_date_violations(date):
            raise UserError(_('The requested contract accounting date is locked.'))

    def _contract_active_events(self):
        return self.contract_events.filtered(lambda e: not e.reversal_of_id and not e.reversal_ids)

    def _contract_receivable(self):
        return self.line_ids.filtered(lambda l: l.account_id.account_type == 'asset_receivable')

    def _contract_entry(self, date, label, specs):
        self.ensure_one()
        self._contract_check_date(date)
        journal = self.company_id.retention_journal_id
        if not journal or journal.type != 'general':
            raise UserError(_('Configure a miscellaneous contract adjustment journal first.'))
        lines = [Command.create({
            'name': label, 'account_id': account.id, 'partner_id': self.commercial_partner_id.id,
            'debit': max(balance, 0), 'credit': max(-balance, 0),
            'currency_id': currency.id, 'amount_currency': amount, 'date_maturity': maturity,
        }) for account, balance, currency, amount, maturity in specs]
        entry = self.env['account.move'].with_company(self.company_id).create({
            'move_type': 'entry', 'company_id': self.company_id.id, 'journal_id': journal.id,
            'date': date, 'ref': label, 'line_ids': lines,
        })
        entry.action_post()
        if entry.date != date:
            raise UserError(_('The requested accounting date is locked.'))
        return entry

    def _contract_event(self, kind, entry, amount, doc_amount, payment=False, source=False, target=False, reversal=False):
        return self.env['contract.retention.event'].sudo().create({
            'company_id': self.company_id.id, 'partner_id': self.commercial_partner_id.id,
            'order_id': self.contract_order_id.id, 'invoice_id': self.id,
            'entry_id': entry.id, 'date': entry.date, 'kind': kind, 'amount': amount,
            'document_currency_id': self.currency_id.id, 'document_amount': doc_amount,
            'payment_id': payment.id if payment else False,
            'source_line_id': source.id if source else False,
            'target_line_id': target.id if target else False,
            'reversal_of_id': reversal.id if reversal else False,
        })

    def _contract_transfer(self, amount, kind, date, source_account, target_account,
                           maturity, source_lines, payment=False, balance=None, report_balance=None):
        # A dedicated clearing debit caps reconciliation to precisely the selected recovery.
        currency = self.currency_id
        if balance is None:
            balance = currency._convert(amount, self.company_id.currency_id, self.company_id, date)
        entry = self._contract_entry(date, '%s: %s' % (kind, self.name), [
            (source_account, -balance, currency, -amount, date),
            (target_account, balance, currency, amount, maturity),
        ])
        source, target = entry.line_ids.sorted('id')
        if source_lines:
            (source_lines.filtered(lambda l: not l.reconciled) | source).reconcile()
        event = self._contract_event(kind, entry, balance if report_balance is None else report_balance,
                                     amount, payment, source, target)
        return event

    def _contract_hold_lines(self):
        events = self._contract_active_events().filtered(lambda e: e.kind == 'hold')
        # Also supports entries created by the initial module version.
        return events.target_line_id or events.entry_id.line_ids.filtered(
            lambda l: l.account_id.account_type == 'asset_current' and l.balance > 0)

    def _contract_validate_invoice(self):
        self.ensure_one()
        orders = self.invoice_line_ids.sale_line_ids.order_id
        if len(orders) > 1:
            raise UserError(_('Create one invoice per sales order to keep project balances unambiguous.'))
        self.contract_order_id = orders
        if not 0 <= self.retention_percent <= 100 or not 0 <= self.advance_percent <= 100 or self.advance_fixed < 0 or self.contract_payable < 0 or self.amount_untaxed < 0:
            raise ValidationError(_('Invalid contract deductions. Use a credit note for negative work.'))
        if self.retention_amount:
            account = self.company_id.retention_account_id
            if not self.retention_handover or self.retention_handover < (self.invoice_date or self.date):
                raise UserError(_('Enter an expected handover date on or after the invoice date.'))
            if account.account_type != 'asset_current' or not account.reconcile:
                raise UserError(_('Configure a reconcilable current asset retention account.'))

    def _contract_apply_invoice(self):
        receivable = self._contract_receivable()
        if len(receivable.account_id) != 1:
            raise UserError(_('Contract invoices must use a single receivable account.'))
        account = receivable.account_id
        if self.retention_amount:
            balance = self.company_currency_id.round(self.retention_amount / self.invoice_currency_rate)
            self._contract_transfer(self.retention_amount, 'hold', self.date, account,
                                    self.company_id.retention_account_id, self.retention_handover,
                                    receivable, balance=balance)
        if self.advance_amount:
            payment = self.advance_payment_id
            credit = payment.move_id.line_ids.filtered(lambda l: l.account_id == account and l.balance < 0)
            self._contract_lock(credit)
            if not payment.move_id:
                raise UserError(_(
                    'Advance %(payment)s has no journal entry, even if its payment status is Paid. '
                    'Configure an Outstanding Receipts account on journal %(journal)s under '
                    'Incoming Payments for %(method)s. Then reset this payment to draft and '
                    'confirm it again before posting the invoice.',
                    payment=payment.display_name, journal=payment.journal_id.display_name,
                    method=payment.payment_method_line_id.display_name,
                ))
            problems = []
            if not payment.contract_is_advance or payment.payment_type != 'inbound' or payment.partner_type != 'customer':
                problems.append(_('The payment must be marked as an incoming customer advance.'))
            if payment.move_id.state != 'posted':
                problems.append(_('The payment journal entry is not posted.'))
            if payment.company_id != self.company_id:
                problems.append(_('The payment and invoice belong to different companies.'))
            if payment.partner_id.commercial_partner_id != self.commercial_partner_id:
                problems.append(_('The payment and invoice belong to different customers.'))
            if payment.contract_order_id != self.contract_order_id:
                problems.append(_(
                    'Sales order mismatch: payment %(payment_order)s; invoice %(invoice_order)s. '
                    'An invoice without sales-order lines requires a customer-only advance.',
                    payment_order=payment.contract_order_id.display_name or _('Customer only'),
                    invoice_order=self.contract_order_id.display_name or _('Customer only'),
                ))
            if payment.date > self.date:
                problems.append(_('The payment date %(payment_date)s is after the invoice accounting date %(invoice_date)s.',
                                  payment_date=payment.date, invoice_date=self.date))
            if len(credit) != 1:
                problems.append(_('The payment must have one credit on the invoice receivable account (%s).',
                                  account.display_name))
            elif credit.currency_id != self.currency_id:
                problems.append(_('Currency mismatch: payment %(payment_currency)s; invoice %(invoice_currency)s.',
                                  payment_currency=credit.currency_id.name, invoice_currency=self.currency_id.name))
            if problems:
                raise UserError(_('Cannot recover advance %s:', payment.display_name) + '\n' + '\n'.join(problems))
            if self.currency_id.compare_amounts(self.advance_amount, -credit.amount_residual_currency) > 0:
                raise UserError(_('Recovery exceeds the remaining advance.'))
            balance = self.company_currency_id.round(self.advance_amount / self.invoice_currency_rate)
            carrying = self.company_currency_id.round(
                self.advance_amount * credit.amount_residual / credit.amount_residual_currency)
            event = self._contract_transfer(self.advance_amount, 'recover', self.date, account,
                                            account, self.date, receivable, payment, balance, carrying)
            (event.target_line_id | credit).reconcile()
            if not event.target_line_id.reconciled:
                raise UserError(_('Advance allocation could not be fully reconciled.'))

    def _contract_prepare_refund(self):
        origin = self.reversed_entry_id
        origin._contract_lock_invoices()
        if origin.state != 'posted' or origin.currency_id != self.currency_id or origin.company_id != self.company_id or origin.commercial_partner_id != self.commercial_partner_id:
            raise UserError(_('A contract credit note must reference a posted invoice in the same company, customer and currency.'))
        previous = self.search([('reversed_entry_id', '=', origin.id), ('state', '=', 'posted'), ('move_type', '=', 'out_refund')])
        if self.amount_untaxed < 0 or self.currency_id.compare_amounts(sum(previous.mapped('amount_untaxed')) + self.amount_untaxed, origin.amount_untaxed) > 0:
            raise UserError(_('Cumulative credit notes cannot exceed the original work value.'))
        if self.date < origin.date:
            raise UserError(_('The credit note cannot precede its invoice.'))
        self.contract_order_id = origin.contract_order_id
        self.advance_payment_id = origin.advance_payment_id
        related_dates = origin.contract_events.mapped('date') + previous.mapped('date')
        if related_dates and self.date < max(related_dates):
            raise UserError(_('Date the credit note on or after existing contract adjustments.'))
        final = self.currency_id.compare_amounts(
            sum(previous.mapped('amount_untaxed')) + self.amount_untaxed, origin.amount_untaxed) == 0
        for field, snapshot in [('retention_amount', 'contract_refund_retention'),
                                ('advance_amount', 'contract_refund_advance')]:
            remaining = self.currency_id.round(origin[field] - sum(previous.mapped(field)))
            self[snapshot] = remaining if final else min(self[field], remaining)
        self.contract_refund_ready = True

    def _contract_apply_refund(self):
        origin = self.reversed_entry_id
        events = origin._contract_active_events()
        receivable = self._contract_receivable()
        account = receivable.account_id
        if self.retention_amount:
            holds = origin._contract_hold_lines()
            self._contract_lock(holds)
            outstanding = sum(holds.mapped('amount_residual_currency'))
            # Credit remaining held retention first; any excess has already become ordinary AR.
            held_credit = min(self.retention_amount, max(outstanding, 0))
            released_credit = self.retention_amount - held_credit
            balance = self.company_currency_id.round(held_credit / origin.invoice_currency_rate)
            if held_credit:
                event = self._contract_transfer(-held_credit, 'hold', self.date, account,
                                               holds.account_id, self.date, receivable, balance=-balance)
                (holds.filtered(lambda l: not l.reconciled) | event.target_line_id).reconcile()
                entry = event.entry_id
            else:
                # No held balance: both reporting adjustments are backed by the credit note itself.
                entry = self
            if released_credit:
                converted = self.company_currency_id.round(released_credit / origin.invoice_currency_rate)
                self._contract_event('hold', entry, -converted, -released_credit)
                self._contract_event('release', entry, -converted, -released_credit)
        if self.advance_amount:
            recoveries = events.filtered(lambda e: e.kind == 'recover')
            payment = origin.advance_payment_id
            debit = recoveries.target_line_id
            credit = payment.move_id.line_ids.filtered(lambda l: l.account_id == account and l.balance < 0)
            self._contract_lock(debit | credit)
            # Reopen only matches against this payment. Other invoice allocations are untouched.
            partials = debit.matched_credit_ids.filtered(lambda p: p.credit_move_id in credit)
            partials.unlink()
            balance = self.company_currency_id.round(self.advance_amount / origin.invoice_currency_rate)
            event = self._contract_transfer(-self.advance_amount, 'recover', self.date, account,
                                           account, self.date, receivable, payment, -balance,
                                           -self.company_currency_id.round(self.advance_amount *
                                               sum(recoveries.mapped('amount')) / sum(recoveries.mapped('document_amount'))))
            (debit.filtered(lambda l: not l.reconciled) | event.target_line_id).reconcile()
            remaining = debit.filtered(lambda l: not l.reconciled)
            if remaining:
                (remaining | credit).reconcile()
        # Odoo's normal credit-note matching runs after our deductions, so only net AR is matched.
        super(Move, origin)._reconcile_reversed_moves(self, False)
        release_lines = events.filtered(lambda e: e.kind == 'release').target_line_id
        open_lines = (release_lines | receivable).filtered(lambda l: not l.reconciled)
        if open_lines and len(open_lines.account_id) == 1:
            open_lines.reconcile()

    def _reconcile_reversed_moves(self, reverse_moves, move_reverse_cancel):
        for origin, reverse in zip(self, reverse_moves):
            if origin.move_type == 'out_invoice' and origin.contract_events:
                continue
            super(Move, origin)._reconcile_reversed_moves(reverse, move_reverse_cancel)
        return reverse_moves

    def _reverse_moves(self, default_values_list=None, cancel=False):
        if self.env['contract.retention.event'].search_count([
                ('entry_id', 'in', self.ids), ('invoice_id', 'not in', self.ids)]):
            raise UserError(_('Reverse contract adjustments through the source invoice.'))
        result = self.env['account.move']
        for move, defaults in zip(self, default_values_list or [{} for m in self]):
            contract = move.move_type == 'out_invoice' and bool(move.contract_events)
            reverse = super(Move, move)._reverse_moves([defaults], cancel=cancel and not contract)
            if contract and cancel:
                reverse._post(soft=False)
            result |= reverse
        return result

    def _post(self, soft=True):
        candidates = self.filtered(lambda m: m.state == 'draft' and m.move_type in ('out_invoice', 'out_refund'))
        candidates._contract_lock_invoices()
        for move in candidates:
            if move.move_type == 'out_invoice':
                move._contract_validate_invoice()
            elif move.reversed_entry_id.contract_events:
                move._contract_prepare_refund()
            if move.retention_amount or move.advance_amount:
                move._contract_check_date(move.date)
                if move._contract_active_events():
                    raise UserError(_('Existing contract allocations must be reversed before reposting.'))
        posted = super()._post(soft=soft)
        for move in candidates & posted:
            if move.move_type == 'out_invoice' and (move.retention_amount or move.advance_amount):
                move._contract_apply_invoice()
            elif move.move_type == 'out_refund' and move.reversed_entry_id.contract_events:
                move._contract_apply_refund()
        return posted

    def button_draft(self):
        managed = self.env['contract.retention.event'].search([('entry_id', 'in', self.ids), ('invoice_id', 'not in', self.ids)])
        if managed:
            raise UserError(_('Reset the source invoice, not its contract adjustment entries.'))
        self._contract_lock_invoices()
        for move in self:
            events = move._contract_active_events()
            if not events:
                continue
            move._contract_check_date(move.date)
            if move.move_type == 'out_refund':
                raise UserError(_('Reverse the credit note with a new invoice; its contract allocations are already posted.'))
            if events.filtered(lambda e: e.kind == 'release') or self.search_count([
                    ('reversed_entry_id', '=', move.id), ('state', '=', 'posted')]):
                raise UserError(_('This invoice has retention releases or credit notes. Use a credit note instead of resetting it.'))
            for entry in events.entry_id:
                reverse = super(Move, entry)._reverse_moves([{'date': move.date, 'ref': _('Reset of %s', move.name)}], cancel=True)
                for event in events.filtered(lambda e: e.entry_id == entry):
                    move._contract_event(event.kind, reverse, -event.amount, -event.document_amount,
                                         event.payment_id, reversal=event)
        return super().button_draft()

    def button_cancel(self):
        if self.env['contract.retention.event'].search_count([('entry_id', 'in', self.ids)]) or any(m._contract_active_events() for m in self):
            raise UserError(_('Use a credit note or reset the source invoice to reverse contract accounting.'))
        return super().button_cancel()

    def action_release_retention(self):
        return {
            'type': 'ir.actions.act_window', 'name': _('Release Retention'),
            'res_model': 'contract.retention.release', 'view_mode': 'form', 'target': 'new',
            'context': {'default_invoice_ids': [Command.set(self.ids)],
                        'default_partner_id': self[:1].commercial_partner_id.id,
                        'default_company_id': self[:1].company_id.id,
                        'default_currency_id': self[:1].currency_id.id},
        }


class Partner(models.Model):
    _inherit = 'res.partner'

    def action_release_retention(self):
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window', 'name': _('Release Retention'),
            'res_model': 'contract.retention.release', 'view_mode': 'form', 'target': 'new',
            'context': {'default_partner_id': self.commercial_partner_id.id},
        }
