from copy import deepcopy

from .settings import *

DATABASES = deepcopy(DATABASES)
DATABASES["default"]["TEST"] = {"NAME": "test_goglobal_acceptance"}

EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"
REMINDERS_PLANNING_ENABLED = False