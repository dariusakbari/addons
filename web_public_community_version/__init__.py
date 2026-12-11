# License LGPL-3.0 or later (https://www.gnu.org/licenses/lgpl-3.0.html).

from . import error_mask
from . import controllers
from . import models

# Applied at import so it covers JSON and XML-RPC errors for this database.
# uninstall_hook removes it again; a restart after uninstall does not reload it.
error_mask.apply()


def uninstall_hook(env):
    error_mask.restore()
