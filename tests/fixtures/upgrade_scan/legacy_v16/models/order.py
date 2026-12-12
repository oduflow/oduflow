from odoo import api, fields, models
from odoo.osv import expression


class FixtureOrder(models.Model):
    _name = 'fixture.order'
    _description = 'Fixture order'

    name = fields.Char(states={'done': [('readonly', True)]})
    amount = fields.Float(group_operator='avg')
    state = fields.Selection([('draft', 'Draft'), ('done', 'Done')])

    _sql_constraints = [
        ('name_uniq', 'unique(name)', 'Name must be unique'),
    ]

    def name_get(self):
        return [(r.id, r.name) for r in self]

    @api.model
    def _name_search(self, name='', args=None, operator='ilike', limit=100, name_get_uid=None):
        return super()._name_search(name, args, operator, limit, name_get_uid=name_get_uid)

    @api.model
    def fields_view_get(self, view_id=None, view_type='form', toolbar=False, submenu=False):
        return super().fields_view_get(view_id, view_type, toolbar, submenu)

    @api.model
    def read_group(self, domain, fields, groupby, offset=0, limit=None, orderby=False, lazy=True):
        return super().read_group(domain, fields, groupby, offset, limit, orderby, lazy)

    def action_check(self):
        if self.user_has_groups('base.group_system'):
            self._cr.execute("SELECT 1")
        domain = expression.AND([[('state', '=', 'draft')], []])
        self.env.registry.clear_cache()
        rules = self.env['ir.rule'].search([])
        return domain, rules
