# Old code used name_get, _sql_constraints = [...], self._cr and attrs="..."; this comment must not match.
from lxml import etree

from odoo import api, fields, models
from odoo.fields import Domain


class CleanOrder(models.Model):
    _name = 'clean.order'
    _description = 'Clean order'
    _rec_names_search = ('name', 'ref')

    name = fields.Char(index='btree_not_null')
    ref = fields.Char()
    amount = fields.Float(aggregator='avg')
    state = fields.Selection([('draft', 'Draft'), ('done', 'Done')])
    tree_depth = fields.Integer()  # a field merely named like tree

    _name_uniq = models.Constraint('UNIQUE(name)', 'Name must be unique')

    @api.depends('name')
    def _compute_display_name(self):
        for rec in self:
            rec.display_name = rec.name

    def _search_display_name(self, operator, value):
        return [('name', operator, value)]

    def action_check(self):
        if self.env.user.has_group('base.group_system'):
            self.env.cr.execute("SELECT 1")
        domain = Domain.AND([Domain('state', '=', 'draft'), Domain.TRUE])
        groups = self._read_group([], ['state'], ['__count'])
        self.env.transaction.invalidate_ormcache()
        ctx = self.env.context
        arch = etree.fromstring('<list/>')
        return domain, groups, ctx, arch
