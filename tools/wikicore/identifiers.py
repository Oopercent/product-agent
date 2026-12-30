"""Stable, non-identifying suffix for team records."""
import base64
import hashlib
import os


def suffix():
    if not os.getenv("KNOWLEDGE_GIT_URL"):
        return ""
    name = os.environ["KNOWLEDGE_GIT_NAME"].strip()
    return "-" + base64.b32encode(hashlib.sha256(name.encode()).digest())[:4].decode().lower()


def short_day(date):
    return date.replace("-", "")[2:]
