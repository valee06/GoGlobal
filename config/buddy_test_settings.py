from copy import deepcopy

from .settings import *

DATABASES = deepcopy(DATABASES)
DATABASES["default"]["TEST"] = {"NAME": "test_goglobal_buddy"}

EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"