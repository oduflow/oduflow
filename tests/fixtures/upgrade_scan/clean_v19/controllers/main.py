from odoo import http


class CleanController(http.Controller):
    @http.route('/clean/ping', type='jsonrpc', auth='user')
    def ping(self):
        return {'ok': True, 'content_type': 'json'}
