# License OPL-1. See the module manifest license key.


def uninstall_hook(env):
    """Remove this module's system parameters, including the API key and sender id."""
    env['ir.config_parameter'].sudo().search([
        ('key', '=like', 'dt_edi_orderful.%'),
    ]).unlink()
