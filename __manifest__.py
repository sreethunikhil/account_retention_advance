{
    'name': 'Contract Retention and Advance Recovery',
    'version': '19.0.2.0.0',
    'summary': 'Progress invoice retention, advance recovery and customer project balances',
    'author': '',
    'license': 'LGPL-3',
    'depends': ['account', 'sale_management', 'l10n_sa'],
    'external_dependencies': {'python': ['xlsxwriter']},
    'data': [
        'security/ir.model.access.csv',
        'security/rules.xml',
        'views/views.xml',
        'wizard/wizard.xml',
        'report/invoice.xml',
    ],
    'installable': True,
}
