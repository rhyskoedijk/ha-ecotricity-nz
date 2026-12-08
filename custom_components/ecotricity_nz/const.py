"""Constants for the Ecotricity NZ integration."""

from __future__ import annotations

import logging
import re
from datetime import date, timedelta
from typing import Final

DOMAIN: Final = "ecotricity_nz"
LOGGER = logging.getLogger(__package__)

CONF_ICP: Final = "icp"
CONF_ACCOUNT_NUMBER: Final = "account_number"
CONF_PASSWORD: Final = "password"  # noqa: S105 - a config key, not a secret
CONF_PLAN_ID: Final = "plan_id"
# Whether the customer is GST registered, so Ecotricity adds GST to their export payments
# from `EXPORT_GST_REGISTERED_ONLY_FROM`. Only offered to ICPs with an export register.
CONF_GST_REGISTERED: Final = "gst_registered"

DEFAULT_GST_REGISTERED: Final = False
GST_FACTOR: Final = 1.15
# From this NZ day, Ecotricity only adds GST to export payments for customers who've told it
# they're GST registered (clause 4.5 of its terms). Before it, every customer's export carried GST.
EXPORT_GST_REGISTERED_ONLY_FROM: Final = date(2027, 1, 1)

LOCAL_TIME_ZONE: Final = "Pacific/Auckland"
# The portal labels NZ wall-clock times with its server's offset; see api/portal.py.
PORTAL_SERVER_TIME_ZONE: Final = "Europe/Berlin"

# How often the pricing coordinator checks whether a fetch is due, while fetches are working. A
# check that isn't due makes no requests. Counted from when the entry loads, which spreads
# installs across the day instead of them all fetching at midnight.
PRICING_CHECK_INTERVAL: Final = timedelta(days=1)
# After a failed pricing fetch, try again after this long, doubling with each failure in a row up
# to the maximum, so a long outage or a broken attestation check costs only a few requests a day.
PRICING_RETRY_INTERVAL: Final = timedelta(hours=1)
PRICING_RETRY_MAX_INTERVAL: Final = timedelta(hours=8)
# Pricing is fetched again at least this often, and at the other times in coordinator.py.
PRICING_FETCH_INTERVAL: Final = timedelta(days=7)
# A chart missing, or not matching the rates, where the network's one rate is taken to apply all
# day is fetched again daily, this many times after the fetch that found it, then only at the
# other times. Prices still work meanwhile, so it isn't worth a daily request indefinitely.
PRICING_MISSING_CHART_RETRIES: Final = 3
# Until the portal gives an import time to learn from (see schedule.py), usage is imported this
# often, counted from when the entry loads.
CONSUMPTION_UPDATE_INTERVAL: Final = timedelta(hours=24)
# When the portal has nothing new, it's checked again this soon (one cheap request) instead of
# waiting another day. With a learnt schedule, it's how often a late import is checked for once
# CONSUMPTION_LATE_PERIOD has passed.
CONSUMPTION_RECHECK_INTERVAL: Final = timedelta(hours=3)
# The portal's import times are kept for this long, up to this many, to learn when it usually
# takes in meter data.
CONSUMPTION_SCHEDULE_WINDOW: Final = timedelta(days=30)
CONSUMPTION_SCHEDULE_SAMPLES: Final = 30
# Usage is checked for this long after the usual import time, plus a random offset of up to
# CONSUMPTION_CHECK_MAX_OFFSET picked once per entry, so installs don't all ask at once.
CONSUMPTION_CHECK_DELAY: Final = timedelta(minutes=10)
CONSUMPTION_CHECK_MAX_OFFSET: Final = timedelta(minutes=10)
# When the portal hasn't imported by the check, it's checked this often for CONSUMPTION_LATE_PERIOD,
# then every CONSUMPTION_RECHECK_INTERVAL.
CONSUMPTION_LATE_RECHECK_INTERVAL: Final = timedelta(minutes=30)
CONSUMPTION_LATE_PERIOD: Final = timedelta(hours=4)
# After a failed update, try again this soon instead of waiting a whole update interval.
RETRY_AFTER_FAILURE: Final = timedelta(minutes=30)
# The portal has refused correct logins for minutes at a time, so a rejected login is only taken
# to mean the credentials are wrong, and reauthentication started, once rejections have gone on
# this long. Until then it's an ordinary failure, retried after RETRY_AFTER_FAILURE.
LOGIN_REJECTED_GRACE: Final = timedelta(hours=3)
# The portal is asked for at most this much half-hourly data per request. It has accepted much
# longer ranges (see docs/api.md), but a row cap hasn't been ruled out, so this stays modest.
CONSUMPTION_CHUNK: Final = timedelta(days=31)
# A missing half-hour newer than this (before the portal's latest data) holds back the import in
# case the portal fills it in; an older one is imported as it stands.
CONSUMPTION_SETTLE_PERIOD: Final = timedelta(days=7)
# Pause between backfill requests so a first run doesn't send the portal a burst of requests.
BACKFILL_PAUSE_SECONDS: Final = 2.0

# Raise a repair issue after this many consecutive failures to read TOU charts or mint tokens.
FAILURE_ISSUE_THRESHOLD: Final = 3

SERVICE_REFRESH: Final = "refresh"

ISSUE_ATTESTATION: Final = "attestation_failed"
ISSUE_TOU_CHART: Final = "tou_chart_unreadable"
ISSUE_PLAN_NOT_FOUND: Final = "plan_not_found"
ISSUE_NETWORK_CATEGORY: Final = "network_category_mismatch"
ISSUE_NETWORK_CATEGORY_UNPRICED: Final = "network_category_unpriced"
# Raised once by the version 3 migration, which takes every customer as not GST registered.
ISSUE_GST_REGISTRATION: Final = "gst_registration"

# 10 digits, 2 letters (network), 3 alphanumeric checksum characters.
ICP_PATTERN: Final = re.compile(r"^\d{10}[A-Z]{2}[A-Z0-9]{3}$")
