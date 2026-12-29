# from odoo import http


# class AccountRetentionAdvance(http.Controller):
#     @http.route('/account_retention_advance/account_retention_advance', auth='public')
#     def index(self, **kw):
#         return "Hello, world"

#     @http.route('/account_retention_advance/account_retention_advance/objects', auth='public')
#     def list(self, **kw):
#         return http.request.render('account_retention_advance.listing', {
#             'root': '/account_retention_advance/account_retention_advance',
#             'objects': http.request.env['account_retention_advance.account_retention_advance'].search([]),
#         })

#     @http.route('/account_retention_advance/account_retention_advance/objects/<model("account_retention_advance.account_retention_advance"):obj>', auth='public')
#     def object(self, obj, **kw):
#         return http.request.render('account_retention_advance.object', {
#             'object': obj
#         })

