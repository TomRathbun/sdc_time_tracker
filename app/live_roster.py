"""Demo employee list for the hosted preview.

Used on first empty-database start and by load_live_roster.py.
These names are fictional. Real staff names must not appear in this demo.
"""

from app.models import Role

# Admin in the product is Role.manager.
LIVE_ROSTER = [
    ("Alex Harper", Role.manager),
    ("Samira Quinn", Role.supervisor),
    ("Jordan Hale", Role.employee),
    ("Casey Nguyen", Role.employee),
    ("Riley Okonkwo", Role.employee),
    ("Morgan Ellis", Role.employee),
]

INITIAL_PIN = "1234"
# Demo testers keep the documented PIN. Production go-live still forces a reset.
PIN_NEEDS_RESET = False
