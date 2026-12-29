import base64
import io
from collections import defaultdict

import xlsxwriter

from odoo import api, fields, models, _
from odoo.exceptions import UserError


class Release(models.TransientModel):
    _name = 'contract.retention.release'
    _description = 'Release invoice retention'
    _check_company_auto = True

    company_id = fields.Many2one('res.company', default=lambda s: s.env.company, required=True)
    partner_id = fields.Many2one('res.partner', required=True)
    currency_id = fields.Many2one('res.currency', default=lambda s: s.env.company.currency_id, required=True)
    invoice_ids = fields.Many2many('account.move', check_company=True, required=True)
    amount = fields.Monetary(required=True, help='Allocated to selected invoices by accounting date, oldest first.')
    date = fields.Date(default=fields.Date.context_today, required=True)

    @api.onchange('company_id', 'partner_id', 'currency_id')
    def _onchange_scope(self):
        self.invoice_ids = self.invoice_ids.filtered(
            lambda m: m.company_id == self.company_id and m.currency_id == self.currency_id
            and m.commercial_partner_id == self.partner_id.commercial_partner_id)

    @api.onchange('invoice_ids')
    def _onchange_invoices(self):
        self.amount = sum(self.invoice_ids._contract_hold_lines().mapped('amount_residual_currency'))

    def action_release(self):
        self.ensure_one()
        invoices = self.invoice_ids.sorted(lambda m: (m.date, m.id))
        if self.company_id not in self.env.companies:
            raise UserError(_('Select an allowed company.'))
        if not invoices or self.currency_id.compare_amounts(self.amount, 0) <= 0:
            raise UserError(_('Select invoices and enter a positive release amount.'))
        if any(m.state != 'posted' or m.move_type != 'out_invoice'
               or m.company_id != self.company_id or m.currency_id != self.currency_id
               or m.commercial_partner_id != self.partner_id.commercial_partner_id
               or m.date > self.date for m in invoices):
            raise UserError(_('Choose posted invoices for the same customer, company and currency, on or before the release date.'))
        invoices._contract_lock_invoices()
        holds = invoices._contract_hold_lines()
        invoices._contract_lock(holds)
        if self.currency_id.compare_amounts(self.amount, sum(holds.mapped('amount_residual_currency'))) > 0:
            raise UserError(_('Release exceeds outstanding retention.'))
        remaining = self.amount
        for invoice in invoices:
            invoice._contract_check_date(self.date)
            lines = invoice._contract_hold_lines().filtered(lambda l: not l.reconciled)
            available = sum(lines.mapped('amount_residual_currency'))
            amount = min(remaining, available)
            if self.currency_id.is_zero(amount):
                continue
            invoice._contract_transfer(amount, 'release', self.date, lines.account_id,
                                       invoice._contract_receivable().account_id, self.date, lines,
                                       balance=invoice.company_currency_id.round(
                                           amount * sum(lines.mapped('amount_residual')) / available))
            remaining = self.currency_id.round(remaining - amount)
            if self.currency_id.is_zero(remaining):
                break
        return {'type': 'ir.actions.act_window_close'}


class Report(models.TransientModel):
    _name = 'contract.retention.report'
    _description = 'Contract balances as at date'
    _check_company_auto = True

    company_id = fields.Many2one('res.company', default=lambda s: s.env.company, required=True)
    date = fields.Date(default=fields.Date.context_today, required=True)
    partner_id = fields.Many2one('res.partner')
    order_id = fields.Many2one('sale.order', check_company=True)
    file = fields.Binary(readonly=True)
    filename = fields.Char(readonly=True)

    def _report_rows(self):
        self.ensure_one()
        if self.company_id not in self.env.companies:
            raise UserError(_('Select an allowed company.'))
        rows = defaultdict(lambda: [0.0] * 5)
        domain = [('company_id', '=', self.company_id.id), ('date', '<=', self.date)]

        def key(partner, order):
            return (partner.commercial_partner_id.id, order.id or False)

        for move in self.env['account.move'].search(domain + [
                ('state', '=', 'posted'), ('move_type', 'in', ['out_invoice', 'out_refund'])]):
            orders = move.contract_order_id or move.invoice_line_ids.sale_line_ids.order_id
            rows[key(move.partner_id, orders if len(orders) == 1 else self.env['sale.order'])][0] += move.amount_untaxed_signed
        for event in self.env['contract.retention.event'].search(domain):
            rows[key(event.partner_id, event.order_id)][{'hold': 1, 'release': 2, 'recover': 4}[event.kind]] += event.amount
        for payment in self.env['account.payment'].search(domain + [
                ('contract_is_advance', '=', True), ('payment_type', '=', 'inbound'),
                ('move_id.state', '=', 'posted')]):
            rows[key(payment.partner_id, payment.contract_order_id)][3] += sum(
                -line.balance for line in payment.move_id.line_ids if line.account_id.account_type == 'asset_receivable')
        return {key: values for key, values in rows.items()
                if (not self.partner_id or key[0] == self.partner_id.commercial_partner_id.id)
                and (not self.order_id or key[1] == self.order_id.id)}

    def action_export(self):
        self.ensure_one()
        rows = self._report_rows()
        output = io.BytesIO()
        book = xlsxwriter.Workbook(output, {
            'in_memory': True, 'strings_to_formulas': False, 'strings_to_urls': False})
        sheet = book.add_worksheet('Contract balances')
        header = book.add_format({'bold': True, 'bg_color': '#DCE6F1'})
        money = book.add_format({'num_format': '#,##0.00'})
        sheet.write_row(0, 0, ['As at', str(self.date), self.company_id.name, self.company_id.currency_id.name])
        sheet.write_row(2, 0, ['Customer', 'Sales order', 'Invoiced excl VAT', 'Held', 'Released',
                              'Retention balance', 'Advance received', 'Recovered', 'Advance balance'], header)
        for row, ((partner_id, order_id), values) in enumerate(sorted(rows.items()), start=3):
            total, held, released, received, recovered = values
            partner = self.env['res.partner'].browse(partner_id)
            order = self.env['sale.order'].browse(order_id)
            sheet.write_row(row, 0, [partner.display_name, order.name or ''])
            sheet.write_row(row, 2, [total, held, released, held - released,
                                     received, recovered, received - recovered], money)
        sheet.set_column(0, 1, 30)
        sheet.set_column(2, 8, 20)
        sheet.freeze_panes(3, 2)
        book.close()
        self.write({'file': base64.b64encode(output.getvalue()), 'filename': 'contract_balances.xlsx'})
        return {'type': 'ir.actions.act_url', 'url': '/web/content?model=%s&id=%s&field=file&filename_field=filename&download=true' % (self._name, self.id), 'target': 'self'}
