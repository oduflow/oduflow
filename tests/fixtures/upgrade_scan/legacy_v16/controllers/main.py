from odoo import http


class FixtureController(http.Controller):
    @http.route('/fixture/ping', type='json', auth='user')
    def ping(self):
        return {'ok': True}
