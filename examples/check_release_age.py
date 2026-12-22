"""Check for the demo standard "Customers are never more than 2 weeks behind main": python3 check_release_age.py

Stands in for a real check (ask the release feed how old the latest release is): exit 0 while the standard
holds, 3 for a notice (it holds, but something should happen), anything else when it's breached.
"""
import sys

DAYS, NOTICE, LIMIT = 10, 9, 14
print(f"the latest release is {DAYS} days old (a breach at {LIMIT})")
sys.exit(0 if DAYS < NOTICE else 3 if DAYS < LIMIT else 1)
